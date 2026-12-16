package rtb

// RTB hot path — порт 1:1 backend/routers/rtb.py::process_bid_request.
// Контракт эндпоинтов и Redis-ключей идентичен Python (см. parity_matrix.md):
// бид, выигранный Go-биддером, биллится Python-бэкендом через bidmeta:{bid_id}.

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"

	"github.com/SMBCreator/central-dsp/bidder-go/internal/domcat"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/feed"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/fx"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/geo"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/metrics"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/pctr"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/prefilter"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/redisx"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/shading"
	"github.com/SMBCreator/central-dsp/bidder-go/internal/targeting"
)

// Handler обслуживает RTB hot path.
type Handler struct {
	store   *feed.Store
	redis   *redisx.Client
	shading *shading.Store
	base    string // базовый URL backend'а для nurl/imp/click
	seat    string
	metrics *metrics.Registry // nil-safe: без реестра метрики не пишутся
	// internalToken — RTB_API_TOKEN: им backend подписывает автопроверку SSP
	// (ssp_check.py), чтобы обойти IP-whitelist партнёра. "" = обход выключен.
	internalToken string
	// trustedProxies — сети (TRUSTED_PROXIES), с которых принимаются
	// X-Forwarded-For / X-Real-IP; иначе клиент = RemoteAddr (audit S-06).
	trustedProxies []*net.IPNet
	// prefilter — O(1)-отсев ботов/чужого гео/datacenter-IP до таргетинга
	// (audit R-03, порт backend/prefilter.py). nil = выключен.
	prefilter *prefilter.Filter
	// idSyncEnabled — ID_SYNC_ENABLED (план predeploy A.6). false = прежняя
	// идентификация deviceIDOf байт в байт, без Redis-вызова и новых метрик.
	idSyncEnabled bool
	// GEO v2 (docs/GEO.md): флаги сопоставления и топ несопоставленных значений SSP.
	geoOpts      geo.Options
	geoUnmatched *geo.Unmatched
	// Справочник «домен → тематика» и самообучение (Фаза 3 ТЗ). nil = выключено.
	domMap     *domcat.Map
	domLearner *domcat.Learner
	// now — часы бюджетного гейта (бизнес-день, even pacing); nil = time.Now.
	// Подменяются только в тестах.
	now func() time.Time
}

func (h *Handler) clock() time.Time {
	if h.now != nil {
		return h.now()
	}
	return time.Now()
}

// SetMetrics подключает реестр метрик (вызывается из main до старта сервера).
func (h *Handler) SetMetrics(r *metrics.Registry) { h.metrics = r }

// SetPrefilter подключает предфильтр (см. internal/prefilter).
func (h *Handler) SetPrefilter(f *prefilter.Filter) { h.prefilter = f }

// SetDomainCats подключает справочник «домен → тематика» и (опционально) учителя.
func (h *Handler) SetDomainCats(m *domcat.Map, l *domcat.Learner) {
	h.domMap, h.domLearner = m, l
}

// SetIDSync включает resolveIdentity (ID_SYNC_ENABLED).
func (h *Handler) SetIDSync(enabled bool) { h.idSyncEnabled = enabled }

// IDSyncEnabled — для лога старта.
func (h *Handler) IDSyncEnabled() bool { return h.idSyncEnabled }

// SetInternalToken задаёт секрет для заголовка internalCheckHeader.
func (h *Handler) SetInternalToken(t string) { h.internalToken = t }

// internalCheckHeader — заголовок автопроверки из кабинета. Значение = RTB_API_TOKEN.
const internalCheckHeader = "X-CentralDSP-Internal-Check"

// skipTokenHeader — "1" вместе с валидным internalCheckHeader: не сверять
// SSP-токен партнёра (открытого токена у backend'а нет). См. Bid.
const skipTokenHeader = "X-CentralDSP-Skip-Token"

func (h *Handler) isInternalCheck(r *http.Request) bool {
	if h.internalToken == "" {
		return false
	}
	given := r.Header.Get(internalCheckHeader)
	return given != "" && subtle.ConstantTimeCompare([]byte(given), []byte(h.internalToken)) == 1
}

// MaxBidRequestBytes — верхняя граница тела OpenRTB-запроса. Типичный запрос
// с несколькими imp, device, user.eids и ext — 5-50 КиБ; 256 КиБ покрывает
// самые «жирные» SSP и при этом не даёт одному партнёру раздувать память.
const MaxBidRequestBytes = 256 << 10

// Бюджет времени на Redis-вызовы внутри одного бид-запроса.
//   - defaultBidBudget используется, когда SSP не прислал tmax;
//   - tmaxNetworkReserve вычитается из tmax SSP (сеть + сериализация ответа);
//   - minBidBudget — нижняя граница: при tmax ниже её продолжаем работать
//     с минимальным бюджетом, а не с нулевым (иначе каждый вызов — таймаут).
const (
	defaultBidBudget   = 80 * time.Millisecond
	tmaxNetworkReserve = 20 * time.Millisecond
	minBidBudget       = 15 * time.Millisecond
)

// bidDeadline переводит tmax (мс, OpenRTB 2.x) в бюджет контекста.
func bidDeadline(tmaxMs int) time.Duration {
	if tmaxMs <= 0 {
		return defaultBidBudget
	}
	budget := time.Duration(tmaxMs)*time.Millisecond - tmaxNetworkReserve
	if budget < minBidBudget {
		return minBidBudget
	}
	if budget > defaultBidBudget {
		// Больше дефолта не берём: SLA биддера — p99 < 80 мс независимо от tmax.
		return defaultBidBudget
	}
	return budget
}

// m*-хелперы nil-safe: hot path не проверяет наличие реестра в каждом месте.
func (h *Handler) mNoBid(reason metrics.NoBidReason) {
	if h.metrics != nil {
		h.metrics.IncNoBid(reason)
	}
}

func (h *Handler) mGateError() {
	if h.metrics != nil {
		h.metrics.IncGateError()
	}
}

// NewHandler создаёт handler со всеми зависимостями hot path.
func NewHandler(store *feed.Store, rc *redisx.Client) *Handler {
	base := os.Getenv("EVENT_BASE_URL")
	if base == "" {
		base = os.Getenv("BACKEND_BASE_URL")
	}
	if base == "" {
		base = "http://localhost:3000"
	}
	h := &Handler{
		store: store,
		redis: rc,
		base:  strings.TrimRight(base, "/"),
		seat:  "central-dsp",
		// Без main (тесты) — те же значения по умолчанию, что у geo_v2.py.
		geoOpts:      geo.Options{RadiusKM: geo.DefaultLatLonRadiusKM},
		geoUnmatched: geo.NewUnmatched(unmatchedGeoLimit),
	}
	if rc != nil {
		h.shading = shading.NewStore(rc.Raw())
	}
	return h
}

type scoredCandidate struct {
	c     *feed.Candidate
	price float64 // эффективная цена после shading
	raw   float64 // цена до shading
	pctr  float64 // pCTR, если модель повлияла на цену (decision log); 0 = нет
	// bidCPC — цена клика CPC line item (0 = CPM). Едет в bidmeta: Python
	// win() такой бид не биллит, click() списывает ровно bidCPC.
	bidCPC float64
	// fxRate — RUB за единицу валюты ответа с наценкой владельца (1 для RUB).
	// bid.price = price / fxRate; Python win() умножает ${AUCTION_PRICE} на него.
	fxRate float64
	// deal — сделка imp.pmp.deals, по которой торгуемся (nil = открытый аукцион);
	// nativeAssets — assets по imp.native.request (nil = legacy фиксированные 1–5).
	deal         *Deal
	nativeAssets []map[string]any
}

// incIncompat — кандидат пропущен как несовместимый со слотом (audit R-04).
func (h *Handler) incIncompat(reason string) {
	if h.metrics != nil {
		h.metrics.IncOpenRTBIncompat(reason)
	}
}

// Bid — POST /rtb/bid/{endpointKey}. Пайплайн — паритет с Python:
// auth -> QPS -> parse -> targeting -> freq (check-only) -> budget reserve ->
// shading (только at=1) -> adm с erid -> bidmeta в Redis -> response.
func (h *Handler) Bid(w http.ResponseWriter, r *http.Request) {
	start := time.Now()
	ctx := r.Context()
	if h.metrics != nil {
		h.metrics.IncBidRequest()
		defer func() { h.metrics.ObserveLatency(time.Since(start).Seconds()) }()
	}

	// 1. Auth: endpointKey -> supply partner (+ опциональный X-CentralDSP-Token,
	//    сверяется по sha256-хэшу из фида, см. partner_auth.go).
	snap := h.store.Snapshot()
	if snap == nil || snap.LoadedAt.IsZero() {
		h.mNoBid(metrics.ReasonFeedNotLoaded)
		http.Error(w, "feed not loaded", http.StatusServiceUnavailable)
		return
	}
	// Audit R-02: снапшот старше FEED_MAX_AGE — не торгуем. Иначе пауза кампании,
	// исчерпанный бюджет, блокировка SSP или отозванный токен не применяются,
	// пока backend недоступен. 503 — SSP видит недоступность и снижает трафик.
	if !h.store.Fresh() {
		h.mNoBid(metrics.ReasonFeedStale)
		http.Error(w, "feed stale", http.StatusServiceUnavailable)
		return
	}
	// Паритет с Python (rtb.py): партнёр торгуется в статусах active и testing.
	// testing = онбординг: реальные биды, чтобы SSP видел ответы; deny-статусы
	// (draft/paused/blocked) фид не отдаёт вовсе (bidder_feed.py).
	partner := snap.Partners[r.PathValue("endpointKey")]
	if partner == nil || !partnerBiddable(partner.Status) {
		h.mNoBid(metrics.ReasonUnknownEndpoint)
		http.Error(w, "unknown endpoint", http.StatusNotFound)
		return
	}
	// Автопроверка из кабинета (ssp_check.py) идёт с IP backend'а и без открытого
	// SSP-токена (в БД только хэш, миграция 032). Поэтому с валидным internal-
	// токеном (RTB_API_TOKEN) она может: (а) пропустить IP-whitelist — как
	// client_ip=None в Python; (б) по заголовку X-CentralDSP-Skip-Token пропустить
	// сверку токена партнёра — это verify_token=False в Python. Негативный тест
	// auth шлёт явный неверный токен без Skip-Token и должен получить 403.
	//
	// Audit S-06: партнёр без выданного/с отозванным токеном закрыт ВСЕГДА —
	// даже для автопроверки (паритет с rtb.py: 403 «SSP token not issued» до
	// verify_token). Невалидный ip_whitelist — тоже 403 (fail-closed).
	internal := h.isInternalCheck(r)
	skipToken := internal && r.Header.Get(skipTokenHeader) == "1" && r.Header.Get(TokenHeader) == ""
	switch verdict := checkPartnerToken(partner, r, time.Now()); {
	case verdict == tokenNoHash:
		h.mNoBid(metrics.ReasonTokenNotIssued)
		http.Error(w, "ssp token not issued", http.StatusForbidden)
		return
	case verdict == tokenMismatch && !skipToken:
		h.mNoBid(metrics.ReasonBadAuth)
		http.Error(w, "invalid ssp token", http.StatusForbidden)
		return
	}
	if partner.WhitelistInvalid {
		h.mNoBid(metrics.ReasonWhitelistInvalid)
		http.Error(w, "partner ip whitelist invalid", http.StatusForbidden)
		return
	}
	if !internal && !h.partnerIPOK(partner, r) {
		h.mNoBid(metrics.ReasonIPDenied)
		http.Error(w, "ip not allowed", http.StatusForbidden)
		return
	}
	endpointKey := r.PathValue("endpointKey")
	if h.metrics != nil {
		h.metrics.IncPartnerRequest(endpointKey)
	}

	// 2. QPS-гейт партнёра. Ошибка Redis — fail-open (биддим), но считаем
	//    gate_errors, чтобы деградация Redis была видна в /metrics.
	if h.redis != nil && partner.QPSLimit > 0 {
		ok, err := h.redis.CheckQPS(ctx, partner.ID, int64(partner.QPSLimit), time.Now().Unix())
		if err != nil {
			h.mGateError()
		} else if !ok {
			h.mNoBid(metrics.ReasonQPSExceeded)
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
	}

	// 3. Parse/validate. Тело ограничено MaxBidRequestBytes: OpenRTB-запрос
	//    редко больше 30-50 КиБ, а без лимита партнёр (или атакующий) может
	//    заставить биддер аллоцировать произвольный объём.
	r.Body = http.MaxBytesReader(w, r.Body, MaxBidRequestBytes)
	var req BidRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		var tooBig *http.MaxBytesError
		if errors.As(err, &tooBig) {
			h.mNoBid(metrics.ReasonParseError)
			http.Error(w, "bid request too large", http.StatusRequestEntityTooLarge)
			return
		}
		h.mNoBid(metrics.ReasonParseError)
		http.Error(w, "invalid bid request", http.StatusBadRequest)
		return
	}
	if req.ID == "" || len(req.Imp) == 0 {
		h.mNoBid(metrics.ReasonEmptyRequest)
		w.WriteHeader(http.StatusNoContent)
		return
	}

	// Предфильтр (audit R-03): как в Python — после парсинга, до таргетинга,
	// Redis и аукциона. Отсечение считается отдельно от no-bid.
	if h.prefilter != nil {
		if reason := h.prefilter.Check(prefilterDevice(req.Device)); reason != "" {
			if h.metrics != nil {
				h.metrics.IncPrefilterDrop(string(reason))
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
	}

	// tmax SSP -> дедлайн контекста для Redis-вызовов (freq/budget/shading).
	// Оставляем запас на сеть до SSP и сериализацию ответа; если tmax не задан
	// или неразумно мал, работаем с дефолтным бюджетом.
	if budget := bidDeadline(req.TMax); budget > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, budget)
		defer cancel()
	}
	auctionType := req.At
	if auctionType == 0 {
		auctionType = 2 // OpenRTB default: second price
	}

	// Валюта ответа (audit R-03, порт fx.py / rtb.py): валюта расчётов
	// партнёра, если SSP её принимает, иначе RUB, иначе no-bid. Внутри всё в
	// RUB; в валюту переводится только bid.price по курсу ЦБ + наценка
	// владельца кампании (internal/fx).
	respCur := fx.ChooseCurrency(req.Cur, partner.Currency)
	if respCur == "" {
		h.mNoBid(metrics.ReasonCurrency)
		w.WriteHeader(http.StatusNoContent)
		return
	}

	view := buildRequestView(&req)
	h.applyDomainCats(view)
	geoRes := h.resolveGeo(&req, partner, snap)
	deviceID := h.identityOf(ctx, &req, partner)

	var bids []Bid
	var rubSum float64
	for i := range req.Imp {
		imp := &req.Imp[i]
		if b, rub := h.bidOnImp(ctx, &req, imp, view, geoRes, deviceID, partner, snap, auctionType, respCur); b != nil {
			bids = append(bids, *b)
			rubSum += rub
		}
	}

	if len(bids) == 0 {
		h.mNoBid(metrics.ReasonNoCandidates)
		w.WriteHeader(http.StatusNoContent)
		return
	}
	if h.metrics != nil {
		// Сумма цен в RUB (метрика rtb_bid_price_cpm_rub_sum) — до конверсии.
		h.metrics.IncBidResponse(len(bids), rubSum)
		h.metrics.IncPartnerBids(endpointKey, len(bids))
	}
	// seat — ID, присвоенный нам этим SSP при onboarding (supply_partners.seat_id);
	// без него — дефолт биддера. Паритет с rtb.py (_seat).
	seat := partner.SeatID
	if seat == "" {
		seat = h.seat
	}
	resp := BidResponse{
		ID:      req.ID,
		Cur:     respCur,
		SeatBid: []SeatBid{{Seat: seat, Bid: bids}},
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(resp)
	slog.Debug("bid", "id", req.ID, "bids", len(bids), "took", time.Since(start))
}

// partnerBiddable — статусы SSP-партнёра, при которых биддер отвечает на запросы.
// Совпадает с фильтром фида (bidder_feed.py) и Python-биддером.
func partnerBiddable(status string) bool {
	return status == "active" || status == "testing"
}

// bidOnImp — кандидаты одного impression: фильтры + выбор лучшей цены.
// bidOnImp возвращает бид (price уже в respCur) и его цену в RUB (для
// метрик); nil, 0 — нет бида на этот imp.
func (h *Handler) bidOnImp(ctx interface{ Done() <-chan struct{} }, req *BidRequest, imp *Imp, view *targeting.RequestView, geoRes *geo.Resolved, deviceID string, partner *feed.Partner, snap *feed.Snapshot, auctionType int, respCur string) (*Bid, float64) {
	rctx, ok := ctx.(interface {
		Done() <-chan struct{}
		Err() error
		Deadline() (time.Time, bool)
		Value(any) any
	})
	if !ok {
		return nil, 0
	}

	adType := impAdType(imp)
	if adType == "" {
		return nil, 0
	}
	// Диагностика отказов (metrics/rejects.go): локальные счётчики, один сброс на imp.
	var tally metrics.RejectTally
	if h.metrics != nil {
		defer h.metrics.AddRejects(&tally)
	}
	if partner.AllowedTypes != nil && len(partner.AllowedTypes) > 0 && !partner.AllowedTypes[adType] {
		tally.Stage(metrics.StagePartnerType)
		return nil, 0
	}

	// Валюты (порт fx.py): imp.bidfloor — в bidfloorcur / req.cur[0] / валюте
	// партнёра; partner.bid_floor — в валюте расчётов партнёра. В RUB они
	// переводятся курсом с наценкой владельца кампании, поэтому floor —
	// per-candidate (ниже); здесь только исходные числа.
	partnerCur := partner.Currency
	floorCur := fx.FloorCurrency(imp.BidFloorCur, req.Cur, partnerCur)

	// OpenRTB-совместимость (audit R-04). Native: assets собираем по
	// imp.native.request; нечитаемый request — весь imp не торгуется.
	nativeReq, err := parseNativeRequest(imp.Native)
	if err != nil {
		h.incIncompat(IncompatNativeMalformed)
		tally.Stage(metrics.StageAdm)
		return nil, 0
	}
	// private_auction=1: SSP принимает только ставки по сделкам (§3.2.11).
	privateOnly := privateAuctionOnly(imp)

	// Собираем прошедших таргетинг кандидатов, сортируем по цене (desc).
	impView := buildImpView(imp)
	var scored []scoredCandidate
	for i := range snap.Candidates {
		c := &snap.Candidates[i]
		if !typeMatches(c, adType, imp) {
			tally.Stage(metrics.StageType)
			continue
		}
		if !h.matchCandidate(c, req, view, partner, snap, adType, &tally) {
			continue
		}
		if !matchGeoV2(c, snap, geoRes) {
			tally.Stage(metrics.StageGeoV2)
			continue
		}
		if c.T != nil && !targeting.MatchImp(feedImpTargeting(c.T), impView) {
			tally.Stage(metrics.StageImpTargeting)
			continue
		}
		var deal *Deal
		if c.T != nil {
			deal = matchedDealObj(imp, c.T.DealIDs)
		}
		if privateOnly && deal == nil {
			h.incIncompat(IncompatPrivateAuction)
			tally.Stage(metrics.StageImpTargeting)
			continue
		}
		if adType == "video" {
			if reason := videoIncompat(imp.Video, c); reason != "" {
				h.incIncompat(reason)
				tally.Stage(metrics.StageType)
				continue
			}
		}
		// Audit R-05: URL креатива не собрать в безопасную разметку / VAST не
		// разбирается — кандидат не торгуется, а не уходит в SSP с дырой.
		if reason := admIncompat(c); reason != "" {
			h.incIncompat(reason)
			tally.Stage(metrics.StageAdm)
			continue
		}
		var nativeAssets []map[string]any
		if adType == "native" && nativeReq != nil {
			assets, ok := buildNativeAssets(nativeReq, c)
			if !ok {
				h.incIncompat(IncompatNativeAsset)
				tally.Stage(metrics.StageAdm)
				continue
			}
			nativeAssets = assets
		}
		// Ретаргетинг-сегменты — единственный Redis-вызов среди фильтров, поэтому
		// после всех in-memory проверок; у большинства line items сегментов нет.
		if c.T != nil && !h.audienceChecked(rctx, c.T.AudienceInclude, c.T.AudienceExclude, deviceID, partner) {
			tally.Stage(metrics.StageAudience)
			continue
		}
		// Курсы с наценкой владельца: floor -> RUB, цена RUB -> валюта ответа.
		// Нет курса — кандидат в этой валюте не торгуется (никогда «как в рублях»).
		// Ставка по сделке: floor и тип аукциона берутся из deal (§3.2.12),
		// deal.bidfloorcur -> bidfloorcur imp -> валюта партнёра.
		impFloor, impFloorCur, candAuction := imp.BidFloor, floorCur, auctionType
		if deal != nil {
			if deal.BidFloor > 0 {
				impFloor = deal.BidFloor
				impFloorCur = fx.FloorCurrency(deal.BidFloorCur, []string{floorCur}, partnerCur)
			}
			if deal.At != 0 {
				candAuction = deal.At
			}
		}
		rateFloor, ok1 := fx.EffectiveRate(impFloorCur, snap.FXRates, c.FXMarkupPercent)
		ratePFloor, ok2 := fx.EffectiveRate(partnerCur, snap.FXRates, c.FXMarkupPercent)
		rateResp, ok3 := fx.EffectiveRate(respCur, snap.FXRates, c.FXMarkupPercent)
		if !ok1 || !ok2 || !ok3 {
			if h.metrics != nil {
				h.metrics.IncFXRateMissing()
			}
			tally.Stage(metrics.StageFX)
			continue
		}
		floor := math.Max(impFloor*rateFloor, partner.BidFloor*ratePFloor)
		// CPC (audit R-03, порт rtb.py): ставка за клик -> эквивалентная CPM
		// через ожидаемый CTR (модель из фида, иначе консервативный fallback).
		// max_bid у CPC — потолок клика, а не CPM; поэтому CPM-клампы ниже
		// (pCTR-множитель, shading) для CPC не применяются.
		var raw, bidCPC float64
		isCPC := c.BidType == "cpc"
		if isCPC {
			bidCPC = c.BidPrice
			if c.MaxBid != nil && *c.MaxBid > 0 && bidCPC > *c.MaxBid {
				bidCPC = *c.MaxBid
			}
			ctr := snap.PCTR.ExpectedCTR(view.Domain, c.CreativeID, deviceTypeName(view.DeviceType), view.Now.UTC().Hour())
			raw = pctr.CPCToCPM(bidCPC, ctr)
		} else {
			raw = c.BidPrice
			if c.MaxBid != nil && *c.MaxBid > 0 && raw > *c.MaxBid {
				raw = *c.MaxBid
			}
		}
		// Python отсекает price < floor до pCTR и shading: множитель не может
		// «спасти» ставку ниже пола.
		if raw < floor {
			tally.Stage(metrics.StageFloor)
			continue
		}
		price := raw
		// Value-based биддинг (Часть B, порт rtb.py): только objective
		// traffic/conversions и bid_type CPM; множитель pctr/baseline зажат
		// в [0.7, 1.3]; floor и max_bid соблюдаются; нет модели/совпадений —
		// базовая цена.
		var pctrUsed float64
		if snap.PCTR != nil && (c.Objective == "traffic" || c.Objective == "conversions") &&
			(c.BidType == "" || c.BidType == "cpm") {
			pred := snap.PCTR.Predict(view.Domain, c.CreativeID, deviceTypeName(view.DeviceType), view.Now.UTC().Hour())
			if mult, ok := pred.Multiplier(); ok {
				price = math.Max(floor, price*mult)
				if c.MaxBid != nil && *c.MaxBid > 0 && price > *c.MaxBid {
					price = *c.MaxBid
				}
				pctrUsed = pred.PCTR
			}
		}
		if h.shading != nil && shading.ShouldShade(c.BidShading, candAuction) {
			factor := h.shading.GetFactor(rctx, c.CampaignID, partner.ID)
			price = shading.Apply(price, factor, floor)
		}
		if price < floor || price <= 0 {
			tally.Stage(metrics.StageFloor)
			continue
		}
		scored = append(scored, scoredCandidate{c: c, price: price, raw: raw, pctr: pctrUsed, bidCPC: bidCPC, fxRate: rateResp, deal: deal, nativeAssets: nativeAssets})
	}
	sort.Slice(scored, func(i, j int) bool { return scored[i].price > scored[j].price })

	for _, sc := range scored {
		c := sc.c
		// Bid-time gate: freq-окна (выигранные показы + in-flight биды этого
		// устройства, audit R-06) + атомарная резервация бюджета кампании И line
		// item в одном Lua-роундтрипе — порт gate_and_reserve. Счётчики окон
		// инкрементирует backend в settle_win (на win), не на imp-пикселе.
		capsList := parseCaps(c)
		bidID := uuid.NewString()
		// test=1 (OpenRTB 3.2.1): SSP проверяет интеграцию — отвечаем реальным
		// бидом, но бюджет не резервируем и деньги не списываем (is_test в bidmeta).
		var reservation redisx.BidReservation
		if h.redis != nil && req.Test != 1 {
			liBudget := 0.0
			if c.LiBudget != nil {
				liBudget = *c.LiBudget
			}
			now := h.clock()
			// Even pacing (audit R-03): дневной бюджет кампании открывается
			// пропорционально прошедшей доле бизнес-дня (+10% burst) — та же
			// формула, что в rtb.py/business_day.even_pacing_budget.
			campBudget := c.CampBudget
			if c.Pacing == "even" {
				campBudget = redisx.EvenPacingBudget(campBudget, now)
			}
			// Audit M-05: одним Lua — дневные бюджеты кампании и группы, доступный
			// баланс рекламодателя и остаток общего бюджета; бид попадает в
			// pending:bids до win/loss/expire (M-06).
			res, okRes, err := h.redis.Reserve(rctx, now, redisx.ReserveInput{
				BidID: bidID, CampaignID: c.CampaignID, LiID: c.LiID, AdvertiserID: c.AdvertiserID,
				Cost: sc.price / 1000.0, CampBudget: campBudget, LiBudget: liBudget,
				AdvBalance: c.AdvBalance, TotalRemaining: c.TotalBudget - c.SpentTotal, HasTotal: c.TotalBudget > 0,
				DeviceID: deviceID, Caps: capsList,
			})
			if err != nil {
				if h.metrics != nil {
					h.metrics.IncGateError()
				}
				slog.Error("gate_and_reserve", "err", err)
				tally.Stage(metrics.StageBudgetGate)
				continue
			}
			if !okRes {
				if h.metrics != nil {
					h.metrics.IncGateReject()
				}
				tally.Stage(metrics.StageBudgetGate)
				continue
			}
			reservation = res
		}

		token, err := SignEventToken(bidID, DefaultTokenTTL)
		if err != nil {
			slog.Error("sign token", "err", err)
			h.abortReservation(rctx, reservation)
			return nil, 0
		}
		// adm собираем до bookkeeping: пустая разметка (admIncompat пропустил,
		// но VAST не собрался) — резерв назад, bidmeta не пишем, кандидат
		// пропущен; иначе SSP получил бы бид без трекеров.
		// Макросы ${CDSP_*}: только у кандидатов, где они есть (шаблоны разобраны
		// при загрузке фида). Остальные идут прежним путём — adm и bidmeta те же.
		impURL, clickTrackerURL, clickLink := c.ImpTrackerURL, c.ClickTrackerURL, ""
		if c.HasMacros() {
			impURL, clickTrackerURL, clickLink = h.expandCreativeURLs(c, buildMacroContext(req, imp, view, c, partner, bidID))
		}
		adm := buildAdmURLs(c, h.base, token, sc.nativeAssets, impURL, clickTrackerURL)
		if adm == "" {
			slog.Warn("adm build failed; candidate skipped", "creative_id", c.CreativeID)
			h.incIncompat(IncompatAdmVAST)
			tally.Stage(metrics.StageAdm)
			h.abortReservation(rctx, reservation)
			continue
		}
		// Audit R-02: bidmeta + событие bid — обязательный bookkeeping. Без bidmeta
		// backend не опознает win/imp/click (rtb.py:_find_bid) — платный показ
		// пройдёт без списания и без учёта. Не удалось записать — резерв
		// возвращаем и бид не отдаём.
		if err := h.persistBidMeta(rctx, bidID, imp, c, partner, sc.price, sc.pctr, sc.bidCPC, respCur, sc.fxRate, view, adType, deviceID, req.Test == 1, reservation, clickLink); err != nil {
			slog.Error("bid bookkeeping failed; no-bid", "bid_id", bidID, "err", err)
			if h.metrics != nil {
				h.metrics.IncBookkeepingError()
			}
			h.abortReservation(rctx, reservation)
			return nil, 0
		}

		nurl := fmt.Sprintf("%s/api/rtb/win?bid=%s&price=${AUCTION_PRICE}", h.base, token)
		// burl (OpenRTB 2.5 §4.3.3): billable-событие SSP. Отдаём всегда — на
		// каком из двух списываются деньги, решает supply_partners.billing_event
		// в backend (R-07): win — как раньше, burl — резерв держится до burl.
		burl := fmt.Sprintf("%s/api/rtb/burl?bid=%s&price=${AUCTION_PRICE}", h.base, token)
		// lurl (OpenRTB 2.5 §4.2.3): SSP сообщает о проигрыше с кодом причины и
		// ценой, которой не хватило. Идёт в Go (/rtb/* -> биддер): освобождаем
		// бюджетный резерв сразу и пишем событие loss для отчёта «почему проигрываем».
		lurl := fmt.Sprintf("%s/rtb/loss?bid=%s&reason=${AUCTION_LOSS}&mtw=${AUCTION_MIN_TO_WIN}", h.base, token)
		w, hgt := 0, 0
		if c.Width != nil {
			w = *c.Width
		}
		if c.Height != nil {
			hgt = *c.Height
		}
		ext, _ := json.Marshal(map[string]string{"erid": c.Erid})
		dealID := ""
		if sc.deal != nil {
			dealID = sc.deal.ID
		}
		// RUB -> валюта ответа тем же курсом, что записан в bidmeta.fx_rate.
		return &Bid{
			ID: bidID, ImpID: imp.ID, Price: roundPrice(sc.price / sc.fxRate),
			AdM: adm, ADomain: admomains(c), CrID: c.CreativeID,
			Cat: c.IABCategories, Attr: c.Attrs,
			NURL: nurl, BURL: burl, LURL: lurl, W: w, H: hgt, DealID: dealID, Ext: ext,
		}, sc.price
	}
	return nil, 0
}

// matchCandidate — таргетинг line item + SSP allowlist + глобальные домен-листы
// + решения оптимизатора / clean traffic / scoring-профиля (audit R-03).
func (h *Handler) matchCandidate(c *feed.Candidate, req *BidRequest, view *targeting.RequestView, partner *feed.Partner, snap *feed.Snapshot, adType string, tally *metrics.RejectTally) bool {
	// badv: домен рекламодателя не должен быть заблокирован SSP.
	if len(req.BAdv) > 0 && c.AdvDomain != "" {
		for _, b := range req.BAdv {
			if strings.EqualFold(strings.TrimPrefix(b, "www."), strings.TrimPrefix(c.AdvDomain, "www.")) {
				tally.Targeting(reasonIdx(targeting.ReasonOther))
				return false
			}
		}
	}
	// bcat: издатель запретил IAB-категории. Совпадение по коду или по его
	// tier-1 родителю (bcat "IAB7" блокирует креатив "IAB7-3"). Креатив без
	// заявленных категорий пропускаем — иначе весь инвентарь с bcat отвалится.
	if len(req.BCat) > 0 && len(c.IABCategories) > 0 && iabBlocked(req.BCat, c.IABCategories) {
		tally.Targeting(reasonIdx(targeting.ReasonOther))
		return false
	}
	// Блоки оптимизатора (optimizer_blocks): любое наблюдаемое измерение — те же
	// десять ключей и та же нормализация, что в rtb.py (camp_blocks).
	if byType := snap.OptBlocks[c.CampaignID]; byType != nil {
		if snap.Blocked(c.CampaignID, "domain", view.Domain) ||
			snap.Blocked(c.CampaignID, "supply_partner", partner.ID) ||
			snap.Blocked(c.CampaignID, "device_type", deviceTypeName(view.DeviceType)) ||
			snap.Blocked(c.CampaignID, "geo_country", view.Country) ||
			snap.Blocked(c.CampaignID, "os", view.OS) ||
			snap.Blocked(c.CampaignID, "browser", targeting.DeviceBrowser(view.UA)) ||
			snap.Blocked(c.CampaignID, "ad_type", adType) ||
			snap.Blocked(c.CampaignID, "creative", c.CreativeID) ||
			snap.Blocked(c.CampaignID, "line_item", c.LiID) ||
			snap.Blocked(c.CampaignID, "hour", strconv.Itoa(view.Now.UTC().Hour())) {
			tally.Targeting(reasonIdx(targeting.ReasonOther))
			return false
		}
	}
	// Глобальные white/blacklist владельца (owner_id -> domains).
	owner := c.OwnerID
	if view.Domain != "" {
		if bl := snap.GBlack[owner]; bl != nil && bl[view.Domain] {
			tally.Targeting(reasonIdx(targeting.ReasonInventoryDomain))
			return false
		}
		if wl := snap.GWhite[owner]; len(wl) > 0 && !wl[view.Domain] {
			tally.Targeting(reasonIdx(targeting.ReasonInventoryDomain))
			return false
		}
		// Clean traffic (тумблер кампании): домен с низким quality score.
		// Только opt-in и только известные домены — fail-open, как в Python.
		if c.CleanTrafficOnly && snap.DirtyDomains[view.Domain] {
			tally.Targeting(reasonIdx(targeting.ReasonInventoryDomain))
			return false
		}
		// Scoring-профиль кампании в режиме enforce: домен ниже порога.
		if sb := snap.ScoringBlocks[c.CampaignID]; sb != nil && sb[view.Domain] {
			tally.Targeting(reasonIdx(targeting.ReasonInventoryDomain))
			return false
		}
	}
	t := c.T
	if t == nil {
		return true
	}
	// SSP allowlist проверяет вызывающая сторона (как в Python).
	if len(t.SSPAllowlist) > 0 {
		allowed := false
		for _, id := range t.SSPAllowlist {
			if id == partner.ID {
				allowed = true
				break
			}
		}
		if !allowed {
			tally.Stage(metrics.StageSSP)
			return false
		}
	}
	if reason := targeting.MatchReason(feedTargetingToMatch(t), view); reason != targeting.ReasonNone {
		tally.Targeting(reasonIdx(reason))
		return false
	}
	return true
}

// reasonIdx — индекс причины отказа таргетинга в metrics.TargetingRejectReasons
// (targeting.Reason идёт с единицы).
func reasonIdx(r targeting.Reason) int { return int(r) - 1 }

// parseCaps — порт _parse_freq_caps: JSONB frequency_caps (объекты
// {impressions, period_hours}) с фолбэком на легаси-поля кампании.
func parseCaps(c *feed.Candidate) []redisx.CapWindow {
	var caps []redisx.CapWindow
	if len(c.FreqCaps) > 0 && string(c.FreqCaps) != "null" {
		var raw []redisx.CapWindow
		if json.Unmarshal(c.FreqCaps, &raw) == nil {
			for _, w := range raw {
				if w.Limit > 0 && w.PeriodHours > 0 && len(caps) < 3 {
					caps = append(caps, w)
				}
			}
		}
	}
	if len(caps) == 0 && c.FreqCapImps != nil && *c.FreqCapImps > 0 {
		hrs := 24
		if c.FreqCapHours != nil && *c.FreqCapHours > 0 {
			hrs = *c.FreqCapHours
		}
		caps = append(caps, redisx.CapWindow{Limit: *c.FreqCapImps, PeriodHours: hrs})
	}
	return caps
}

func b01int(b bool) int {
	if b {
		return 1
	}
	return 0
}

// persistBidMeta пишет bidmeta:{bid_id} — формат Python.
func (h *Handler) persistBidMeta(ctx interface {
	Done() <-chan struct{}
	Err() error
	Deadline() (time.Time, bool)
	Value(any) any
}, bidID string, imp *Imp, c *feed.Candidate, partner *feed.Partner, price, pctrUsed, bidCPC float64, respCur string, fxRate float64, view *targeting.RequestView, adType, deviceID string, isTest bool, res redisx.BidReservation, clickLink string) error {
	if h.redis == nil {
		// Без Redis биддер в degraded-режиме (только dev): bookkeeping невозможен,
		// но и резервов нет — бид уходит как раньше.
		return nil
	}
	rdb := h.redis.Raw()
	dt := deviceTypeName(view.DeviceType)
	browser := targeting.DeviceBrowser(view.UA)
	testFlag := 0
	if isTest {
		testFlag = 1
	}
	businessDate := res.BusinessDate
	if businessDate == "" {
		businessDate = redisx.BusinessDate(time.Now())
	}
	hasTotal, hasLi := 0, 0
	if res.HasTotal {
		hasTotal = 1
	}
	if res.HasLi {
		hasLi = 1
	}
	// bidmeta читает backend в win/imp/click (rtb.py:_find_bid) — формат Python,
	// плюс is_test, чтобы win по тестовому запросу не списывал деньги, и
	// описание резерва (audit M-04/M-06): business_date, advertiser_id, reserve,
	// has_total, has_li — по ним loss/expire/win двигают ровно те ключи, что
	// были зарезервированы. Inventory-измерения (bundle/publisher/tagid/
	// region/city) — audit E-01: win/imp/click/loss наследуют их от бида,
	// иначе в группировках «по площадкам» они попадают в «—».
	metaMap := map[string]any{
		"bid_id": bidID, "imp_id": imp.ID,
		"campaign_id": c.CampaignID, "line_item_id": c.LiID,
		"creative_id": c.CreativeID, "supply_partner_id": partner.ID,
		"advertiser_id": c.AdvertiserID,
		"price":         roundPrice(price),
		"reserve":       res.Reserve,
		"has_total":     hasTotal,
		"has_li":        hasLi,
		"device_type":   dt, "geo_country": view.Country, "ad_type": adType,
		"geo_region": view.Region, "geo_city": view.City,
		"domain": view.Domain, "bundle": view.Bundle, "publisher_id": view.PubID, "tagid": imp.TagID,
		"os": view.OS, "browser": browser,
		"is_test":       testFlag,
		"business_date": businessDate,
		// CPC (R-03): Python win() такой бид не биллит, click() списывает bid_cpc.
		"bid_type": bidTypeName(c.BidType),
		"bid_cpc":  bidCPCMeta(bidCPC),
		// Валюта ответа и курс бида: win() переводит ${AUCTION_PRICE} в RUB
		// тем же курсом (rtb.py:_clearing_price_rub) — без дрейфа к моменту нотиса.
		"cur":     respCur,
		"fx_rate": fxRate,
		// Frequency cap (R-06): устройство и окна бида. Python settle_win по ним
		// инкрементирует freq:*, Go loss/sweeper — снимает in-flight слот freqinf.
		"fdev":  deviceID,
		"fcaps": res.Caps,
		"fwin":  b01int(partner.FreqCapOnWin),
	}
	// Ссылка перехода с развёрнутыми макросами: клик-редирект (rtb.py click)
	// берёт её отсюда; без поля — прежний click_url креатива из БД.
	if clickLink != "" {
		metaMap["click_url"] = clickLink
	}
	meta, _ := json.Marshal(metaMap)
	if err := rdb.Set(ctx, "bidmeta:"+bidID, meta, time.Hour).Err(); err != nil {
		return fmt.Errorf("set bidmeta: %w", err)
	}

	// Событие «bid» -> Redis Stream -> backend/events_consumer.py -> bid_events +
	// stats_hourly.bids. Расширенные поля (tagid/publisher/bundle/city/region)
	// нужны отчётам «по площадкам» и оптимизатору. Все значения — строки: так
	// их читает XREADGROUP на стороне Python.
	ev := map[string]any{
		"type":              "bid",
		"bid_id":            bidID,
		"imp_id":            imp.ID,
		"campaign_id":       c.CampaignID,
		"line_item_id":      c.LiID,
		"creative_id":       c.CreativeID,
		"supply_partner_id": partner.ID,
		"price":             strconv.FormatFloat(roundPrice(price), 'f', 4, 64),
		"bidfloor":          strconv.FormatFloat(imp.BidFloor, 'f', 4, 64),
		"device_type":       dt,
		"geo_country":       view.Country,
		"geo_region":        view.Region,
		"geo_city":          view.City,
		"ad_type":           adType,
		"domain":            view.Domain,
		"bundle":            view.Bundle,
		"publisher_id":      view.PubID,
		"tagid":             imp.TagID,
		"os":                view.OS,
		"browser":           browser,
		"is_test":           strconv.Itoa(testFlag),
		"ts":                strconv.FormatInt(time.Now().Unix(), 10),
		// Decision log (bid_events.pctr): какой pCTR повлиял на цену — для
		// offline-оценки модели. "" = базовый биддинг, consumer пишет NULL.
		"pctr": formatPCTR(pctrUsed),
	}
	// Событие bid — единственный путь бида в bid_events/stats_hourly; без него
	// win/imp/click повиснут без «родителя», а отчёт win-rate/CPA поедет (R-02).
	if err := h.redis.EmitEvent(ctx, ev); err != nil {
		if h.metrics != nil {
			h.metrics.IncEventEmitError()
		}
		return fmt.Errorf("xadd bid event: %w", err)
	}
	// clidmap — вторичен: его отсутствие лишь ослабляет ретаргетинг для одного
	// бида, а не теряет деньги. Логируем, бид не отменяем.
	// Retargeting bridge: clid == bid_id после клика. Ключ и TTL — контракт с
	// backend/audiences.py (resolve_clid читает clidmap:{bid_id}, CLIDMAP_TTL 7d):
	// пиксель на лендинге может сработать через дни после клика. Раньше Go писал
	// clid:{bid} на 24h — пиксель его не находил, сегменты с Go-трафика не росли.
	if deviceID != "" {
		if err := rdb.Set(ctx, clidMapPrefix+bidID, deviceID, clidMapTTL).Err(); err != nil {
			slog.Warn("set clidmap", "bid_id", bidID, "err", err)
		}
	}
	return nil
}

// abortReservation возвращает резерв бида, который решили не отдавать SSP
// (bookkeeping не записался). Идёт по тому же Lua, что loss/expired, поэтому
// идемпотентен и переводит bidstate в терминальное 'aborted'. Пустой резерв
// (test=1, Redis nil) — no-op. Ошибку только логируем: если и это не удалось,
// pending:bids подберёт sweeper (expired) — деньги вернутся, пусть и позже.
func (h *Handler) abortReservation(ctx context.Context, res redisx.BidReservation) {
	if h.redis == nil || res.BidID == "" {
		return
	}
	if _, err := h.redis.ReleaseBid(ctx, res, "aborted"); err != nil {
		slog.Error("abort reservation", "bid_id", res.BidID, "err", err)
	}
}

const (
	clidMapPrefix = "clidmap:"
	clidMapTTL    = 7 * 24 * time.Hour
	// audz:{segment_id} — ZSET device_id -> expires_at (unix); наполняет пиксель
	// (audiences.py). Per-member expiry (audit R-06): старый aud:* SET с одним
	// EXPIRE на ключ продлевал всех участников при каждом новом.
	audiencePrefix = "audz:"
)

// audienceOK — порт check_audiences (backend/audiences.py): устройство должно
// быть хотя бы в одном include-сегменте и ни в одном exclude. Членство =
// ZSCORE есть и в будущем (просроченный, но ещё не вычищенный участник — уже
// не участник). Fail-open при ошибке Redis (торгуем как без сегментов) —
// паритет с Python. Без device_id include невыполним, exclude — не мешает.
func (h *Handler) audienceOK(ctx context.Context, include, exclude []string, deviceID string) bool {
	if len(include) == 0 && len(exclude) == 0 {
		return true
	}
	if deviceID == "" {
		return len(include) == 0
	}
	if h.redis == nil {
		return true
	}
	pipe := h.redis.Raw().Pipeline()
	cmds := make([]*redis.FloatCmd, 0, len(include)+len(exclude))
	for _, sid := range include {
		cmds = append(cmds, pipe.ZScore(ctx, audiencePrefix+sid, deviceID))
	}
	for _, sid := range exclude {
		cmds = append(cmds, pipe.ZScore(ctx, audiencePrefix+sid, deviceID))
	}
	// redis.Nil от ZScore = не участник; любая другая ошибка = fail-open.
	if _, err := pipe.Exec(ctx); err != nil && !errors.Is(err, redis.Nil) {
		return true
	}
	now := float64(time.Now().Unix())
	member := func(c *redis.FloatCmd) bool { return c.Err() == nil && c.Val() > now }
	if len(include) > 0 {
		anyIn := false
		for _, c := range cmds[:len(include)] {
			if member(c) {
				anyIn = true
				break
			}
		}
		if !anyIn {
			return false
		}
	}
	for _, c := range cmds[len(include):] {
		if member(c) {
			return false
		}
	}
	return true
}

// Win — POST /rtb/win (внутренний; в prod win идёт на backend /api/rtb/win).
func (h *Handler) Win(w http.ResponseWriter, r *http.Request) {
	if VerifyEventToken(r.URL.Query().Get("bid")) == "" {
		http.Error(w, "invalid event token", http.StatusForbidden)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// Loss — POST /rtb/loss: освобождение бюджетного резерва.
func (h *Handler) Loss(w http.ResponseWriter, r *http.Request) {
	bidID := VerifyEventToken(r.URL.Query().Get("bid"))
	if bidID == "" {
		http.Error(w, "invalid event token", http.StatusForbidden)
		return
	}
	// reason — OpenRTB Loss Reason Code (${AUCTION_LOSS}); mtw — минимальная
	// цена для выигрыша (${AUCTION_MIN_TO_WIN}). SSP может не подставить макросы —
	// тогда строки остаются как есть, и мы пишем пусто.
	reason := macroOrEmpty(r.URL.Query().Get("reason"))
	mtw := macroOrEmpty(r.URL.Query().Get("mtw"))
	if h.redis != nil {
		ctx := r.Context()
		raw, err := h.redis.Raw().Get(ctx, "bidmeta:"+bidID).Result()
		if err == nil {
			var meta struct {
				CampaignID      string  `json:"campaign_id"`
				LineItemID      string  `json:"line_item_id"`
				CreativeID      string  `json:"creative_id"`
				SupplyPartnerID string  `json:"supply_partner_id"`
				Price           float64 `json:"price"`
				DeviceType      string  `json:"device_type"`
				GeoCountry      string  `json:"geo_country"`
				AdType          string  `json:"ad_type"`
				GeoRegion       string  `json:"geo_region"`
				GeoCity         string  `json:"geo_city"`
				Domain          string  `json:"domain"`
				Bundle          string  `json:"bundle"`
				PublisherID     string  `json:"publisher_id"`
				TagID           string  `json:"tagid"`
				OS              string  `json:"os"`
				Browser         string  `json:"browser"`
				IsTest          int     `json:"is_test"`
			}
			if json.Unmarshal([]byte(raw), &meta) == nil && meta.CampaignID != "" {
				// Audit M-06: терминальное состояние loss и возврат резерва — один
				// атомарный Lua. Повторный lurl, loss после win или после expire
				// ничего не двигают (released=false) и событие не дублируют.
				released := true
				if meta.IsTest == 0 {
					res, ok := redisx.ParseReservation(raw)
					if ok {
						res.BidID = bidID
						var rerr error
						released, rerr = h.redis.ReleaseBid(ctx, res, "loss")
						if rerr != nil {
							// Ничего не помечено: SSP может повторить lurl, sweeper
							// дожмёт expire — резерв не потеряется.
							slog.Warn("release_bid", "err", rerr, "bid", bidID)
							if h.metrics != nil {
								h.metrics.IncGateError()
							}
							w.WriteHeader(http.StatusNoContent)
							return
						}
					}
				} else if first, _ := h.redis.Raw().SetNX(ctx, redisx.BidStateKey(bidID), "loss", redisx.BidStateTTL).Result(); !first {
					released = false
				}
				if !released {
					w.WriteHeader(http.StatusNoContent)
					return
				}
				if h.metrics != nil {
					h.metrics.IncLossRelease()
				}
				if err := h.redis.EmitEvent(ctx, map[string]any{
					"type": "loss", "bid_id": bidID,
					"campaign_id": meta.CampaignID, "line_item_id": meta.LineItemID,
					"creative_id": meta.CreativeID, "supply_partner_id": meta.SupplyPartnerID,
					"price":       strconv.FormatFloat(meta.Price, 'f', 4, 64),
					"loss_reason": reason, "min_to_win": mtw,
					"device_type": meta.DeviceType, "geo_country": meta.GeoCountry,
					"geo_region": meta.GeoRegion, "geo_city": meta.GeoCity,
					"ad_type": meta.AdType, "domain": meta.Domain, "bundle": meta.Bundle,
					"publisher_id": meta.PublisherID, "tagid": meta.TagID,
					"os": meta.OS, "browser": meta.Browser,
					"is_test": strconv.Itoa(meta.IsTest),
					"ts":      strconv.FormatInt(time.Now().Unix(), 10),
				}); err != nil {
					slog.Warn("emit loss event", "err", err)
					if h.metrics != nil {
						h.metrics.IncEventEmitError()
					}
				}
			}
		}
	}
	w.WriteHeader(http.StatusNoContent)
}

// macroOrEmpty — если SSP не подставил макрос (осталось "${...}"), возвращаем "".
func macroOrEmpty(v string) string {
	if strings.HasPrefix(v, "${") {
		return ""
	}
	return v
}

// Imp — POST /rtb/imp (в prod imp идёт на backend /api/rtb/imp).
func (h *Handler) Imp(w http.ResponseWriter, r *http.Request) {
	w.WriteHeader(http.StatusNoContent)
}

// FeedReload — POST /internal/feed/reload: немедленный рефреш фида.
// Требует internalCheckHeader = RTB_API_TOKEN; иначе 403 (или 404, если токен
// не настроен — эндпоинта «как бы нет»).
func (h *Handler) FeedReload(w http.ResponseWriter, r *http.Request) {
	if h.internalToken == "" {
		http.NotFound(w, r)
		return
	}
	if !h.isInternalCheck(r) {
		http.Error(w, "forbidden", http.StatusForbidden)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	// Audit R-02: возвращаем реальный результат. Backend (ssp_check) по нему
	// понимает, попала ли новая кампания в снапшот, а не получает «ok: true»
	// при упавшем рефреше.
	err := h.store.Refresh(ctx)
	st := h.store.Status()
	w.Header().Set("Content-Type", "application/json")
	body := map[string]any{
		"ok":               err == nil,
		"campaigns":        h.store.Len(),
		"feed_age_seconds": st.Age.Seconds(),
		"stale":            st.Stale,
	}
	if err != nil {
		body["error"] = err.Error()
		w.WriteHeader(http.StatusBadGateway)
	}
	_ = json.NewEncoder(w).Encode(body)
}

// Причины неготовности биддера (audit O-05). Порядок — приоритет для поля
// status в /healthz: без фида Redis уже не важен.
const (
	NotReadyFeedNotLoaded = "feed_not_loaded"
	NotReadyFeedStale     = "feed_stale"
	NotReadyRedisDown     = "redis_down"
)

// readinessRedisTimeout — предел ожидания PING при проверке готовности. Redis
// на hot path отвечает за доли миллисекунды; полсекунды — уже «лежит».
const readinessRedisTimeout = 500 * time.Millisecond

// Readiness — снимок готовности биддера торговать. Общий источник для
// GET /healthz и gauge bidder_ready, чтобы HTTP-статус и метрика не расходились.
type Readiness struct {
	Ready           bool
	Reasons         []string // подмножество NotReady*, в порядке приоритета
	Feed            feed.Status
	RedisConfigured bool
	RedisOK         bool
}

// Status — первая причина или "ok".
func (rd Readiness) Status() string {
	if len(rd.Reasons) == 0 {
		return "ok"
	}
	return rd.Reasons[0]
}

// Readiness проверяет зависимости, без которых биддер не должен получать
// трафик: фид загружен и не старше FEED_MAX_AGE (R-02), сконфигурированный
// Redis отвечает на PING. Без Redis резервы бюджета, freq cap, pending:burl и
// bidmeta невозможны — бид уходил бы без учёта денег, поэтому это неготовность,
// а не деградация. Redis == nil (dev без REDIS_URL) готовность не трогает:
// в production конфиг требует REDIS_URL на старте.
func (h *Handler) Readiness(ctx context.Context) Readiness {
	rd := Readiness{Feed: h.store.Status(), RedisConfigured: h.redis != nil}
	if !rd.Feed.Loaded {
		rd.Reasons = append(rd.Reasons, NotReadyFeedNotLoaded)
	} else if rd.Feed.Stale {
		rd.Reasons = append(rd.Reasons, NotReadyFeedStale)
	}
	if h.redis != nil {
		pingCtx, cancel := context.WithTimeout(ctx, readinessRedisTimeout)
		rd.RedisOK = h.redis.Ping(pingCtx) == nil
		cancel()
		if !rd.RedisOK {
			rd.Reasons = append(rd.Reasons, NotReadyRedisDown)
		}
	}
	rd.Ready = len(rd.Reasons) == 0
	return rd
}

// Livez — GET /livez: liveness. 200, пока процесс и HTTP-сервер отвечают; не
// зависит ни от фида, ни от Redis. Только его использует Docker HEALTHCHECK:
// отказ зависимости не должен переводить живой процесс в unhealthy и
// запускать restart-семантику оркестратора.
func (h *Handler) Livez(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write([]byte(`{"status":"alive"}` + "\n"))
}

// Healthz — GET /healthz: readiness. 200 только когда биддер реально способен
// торговать (см. Readiness), иначе 503 — балансировщик/деплой/preprod_check
// выводят инстанс из ротации вместо того, чтобы SSP получали no-bid. В теле
// только безопасные причины и счётчики: без адресов, ошибок соединения и
// текста исключений (они в логах и в /internal/feed/reload за токеном).
func (h *Handler) Healthz(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	rd := h.Readiness(r.Context())
	if !rd.Ready {
		w.WriteHeader(http.StatusServiceUnavailable)
	}
	reasons := rd.Reasons
	if reasons == nil {
		reasons = []string{}
	}
	body := map[string]any{
		"status":           rd.Status(),
		"ready":            rd.Ready,
		"reasons":          reasons,
		"campaigns":        rd.Feed.Candidates,
		"partners":         rd.Feed.Partners,
		"feed_age_sec":     int(rd.Feed.Age.Seconds()),
		"feed_max_age_sec": int(rd.Feed.MaxAge.Seconds()),
		"feed_loaded":      rd.Feed.Loaded,
		"redis":            rd.RedisOK,
		"redis_configured": rd.RedisConfigured,
	}
	_ = json.NewEncoder(w).Encode(body)
}

// --- helpers ---

// formatPCTR — значение stream-поля pctr; пустая строка, если модель не
// влияла на цену (consumer -> NULL).
func formatPCTR(p float64) string {
	if p <= 0 {
		return ""
	}
	return strconv.FormatFloat(p, 'f', 6, 64)
}

// prefilterDevice — проекция device для предфильтра; nil-device = пустые поля
// (тогда сработает no_device_id, как req.get("device") or {} в Python).
func prefilterDevice(d *Device) prefilter.Device {
	if d == nil {
		return prefilter.Device{}
	}
	pd := prefilter.Device{UA: d.UA, IFA: d.IFA, IP: d.IP, IPv6: d.IPv6}
	if d.Geo != nil {
		pd.Country = d.Geo.Country
	}
	return pd
}

// deviceTypeName — OpenRTB devicetype -> имя измерения (DEVICE_TYPES.get(..., "unknown")).
func deviceTypeName(dt int) string {
	if name := targeting.DeviceTypes[dt]; name != "" {
		return name
	}
	return "unknown"
}

// applyDomainCats определяет источник категорий площадки. Есть категории в
// запросе — они главные, справочник не используется, а по домену идёт обучение.
// Нет — берём категории из справочника «домен → тематика»; для iab_allow_unknown
// они считаются определёнными (SiteCats непуст). Без справочника поведение
// прежнее, метка источника не ставится.
func (h *Handler) applyDomainCats(v *targeting.RequestView) {
	if h.domMap == nil && h.domLearner == nil {
		return
	}
	if len(v.SiteCats) > 0 {
		v.CatSource = "request"
		h.metrics.IncCatSource("request")
		if h.domLearner != nil && v.Env == "site" {
			if d := domcat.Normalize(v.Domain); d != "" {
				h.domLearner.Observe(d, v.SiteCats)
			}
		}
		return
	}
	if h.domMap == nil {
		return
	}
	if d := domcat.Normalize(v.Domain); d != "" {
		if cats := h.domMap.Lookup(d); len(cats) > 0 {
			v.SiteCats = cats
			v.CatSource = "domain_map"
			h.metrics.IncCatSource("domain_map")
		}
	}
}

func buildRequestView(req *BidRequest) *targeting.RequestView {
	v := &targeting.RequestView{Now: time.Now(), Env: "site"}
	if d := req.Device; d != nil {
		v.UA = strings.ToLower(d.UA)
		v.OS = targeting.DeviceOS(d.OS, d.UA)
		v.OSV = strings.TrimSpace(d.OSV)
		v.DeviceType = d.DeviceType
		v.Language = strings.ToLower(d.Language)
		v.ConnType = d.ConnectionType
		v.Carrier = strings.ToLower(strings.TrimSpace(d.Carrier))
		v.IP = d.IP
		if v.IP == "" {
			v.IP = d.IPv6
		}
		v.DNT = d.DNT == 1 || d.LMT == 1
		v.Make = strings.ToLower(strings.TrimSpace(d.Make))
		if d.Geo != nil {
			v.Country = strings.ToUpper(d.Geo.Country)
			v.Region = strings.ToLower(d.Geo.Region)
			v.City = strings.ToLower(d.Geo.City)
		}
	}
	// Python: site = req.site or req.app — приоритет у site, если переданы оба.
	var pub *Publisher
	var content *Content
	var kw, page string
	switch {
	case req.Site != nil:
		s := req.Site
		v.Domain = strings.ToLower(s.Domain)
		pub, content, kw, page = s.Publisher, s.Content, s.Keywords, s.Page
		if req.App != nil {
			v.Env = "app"
			v.Bundle = strings.ToLower(req.App.Bundle)
		}
	case req.App != nil:
		a := req.App
		v.Env = "app"
		v.Bundle = strings.ToLower(a.Bundle)
		// domain для allow/block-листов: Python берёт site.domain or site.bundle из объекта app.
		v.Domain = strings.ToLower(a.Domain)
		if v.Domain == "" {
			v.Domain = v.Bundle
		}
		pub, content, kw = a.Publisher, a.Content, a.Keywords
	}
	v.SiteCats = requestCats(req)
	if pub != nil {
		v.PubID = strings.TrimSpace(pub.ID)
	}
	var cKw, cTitle string
	if content != nil {
		cKw, cTitle = content.Keywords, content.Title
	}
	v.Keywords = targeting.KeywordHaystack(kw, cKw, page, cTitle)
	v.KWSrc = targeting.KWSources{kw, cKw, page, cTitle}
	if u := req.User; u != nil {
		v.Gender = strings.ToUpper(strings.TrimSpace(u.Gender))
		v.YOB = u.YOB
	}
	if r := req.Regs; r != nil {
		v.COPPA = r.COPPA == 1
		v.GDPR = r.GDPR == 1
		if !v.GDPR && len(r.Ext) > 0 {
			var ext struct {
				GDPR int `json:"gdpr"`
			}
			if json.Unmarshal(r.Ext, &ext) == nil && ext.GDPR == 1 {
				v.GDPR = true
			}
		}
	}
	v.SChainOK = schainComplete(req.Source)
	return v
}

// schainComplete — source.schain (2.6) или source.ext.schain (2.5) присутствует,
// complete=1 и есть хотя бы одна нода. Нужен для targeting.schain_required.
func schainComplete(src *Source) bool {
	if src == nil {
		return false
	}
	sc := src.SChain
	if sc == nil && len(src.Ext) > 0 {
		var ext struct {
			SChain *SupplyChain `json:"schain"`
		}
		if json.Unmarshal(src.Ext, &ext) == nil {
			sc = ext.SChain
		}
	}
	return sc != nil && sc.Complete == 1 && len(sc.Nodes) > 0
}

// buildImpView — плоское представление imp для targeting.MatchImp (один раз на imp).
func buildImpView(imp *Imp) *targeting.ImpView {
	v := &targeting.ImpView{
		Interstitial: imp.Instl == 1,
		Secure:       imp.Secure == 1,
		Rewarded:     imp.Rwdd == 1,
	}
	if imp.Banner != nil {
		v.Pos = imp.Banner.Pos
	} else if imp.Video != nil {
		v.Pos = imp.Video.Pos
	}
	if imp.Video != nil {
		v.HasVideo = true
		v.VideoMaxDuration = imp.Video.MaxDuration
		v.VideoSkippable = imp.Video.Skip == 1
		v.VideoPlacement = imp.Video.Plcmt
		if v.VideoPlacement == 0 {
			v.VideoPlacement = imp.Video.Placement
		}
		v.VideoProtocols = imp.Video.Protocols
	}
	// Viewability: доля 0..1 -> проценты; нет метрики = -1.
	v.Viewability = -1
	for _, m := range imp.Metric {
		if strings.EqualFold(m.Type, "viewability") {
			pct := int(m.Value*100 + 0.5)
			if m.Value > 1 { // некоторые SSP шлют уже проценты
				pct = int(m.Value + 0.5)
			}
			if pct > v.Viewability {
				v.Viewability = pct
			}
		}
	}
	if !v.Rewarded && len(imp.Ext) > 0 {
		var ext struct {
			Rewarded int `json:"rewarded"`
		}
		if json.Unmarshal(imp.Ext, &ext) == nil && ext.Rewarded == 1 {
			v.Rewarded = true
		}
	}
	if imp.PMP != nil {
		for _, d := range imp.PMP.Deals {
			if d.ID != "" {
				v.DealIDs = append(v.DealIDs, d.ID)
			}
		}
	}
	return v
}

// identityOf — ключ пользователя для аудиторий и frequency cap. Флаг ID sync
// выключен — прежний deviceIDOf; включён — resolveIdentity (A.6) + метрика источника.
func (h *Handler) identityOf(ctx context.Context, req *BidRequest, partner *feed.Partner) string {
	if !h.idSyncEnabled {
		return deviceIDOf(req, partner.ID)
	}
	key, source := h.resolveIdentity(ctx, req, partner)
	if h.metrics != nil {
		h.metrics.IncIdentitySource(partner.ID, source)
	}
	return key
}

// audienceChecked — audienceOK + метрика bidder_audience_match_total при ID sync.
func (h *Handler) audienceChecked(ctx context.Context, include, exclude []string, deviceID string, partner *feed.Partner) bool {
	ok := h.audienceOK(ctx, include, exclude, deviceID)
	if h.idSyncEnabled && h.metrics != nil && (len(include) > 0 || len(exclude) > 0) {
		result := "nomatch"
		switch {
		case deviceID == "":
			result = "no_identity"
		case ok:
			result = "match"
		}
		h.metrics.IncAudienceMatch(partner.ID, result)
	}
	return ok
}

// deviceIDOf — ключ пользователя для freq caps, audiences и clidmap.
//
// F-A1:
//   - Нулевой IFA (LAT/ATT: "00000000-0000-0000-0000-000000000000") — не
//     идентификатор: иначе все такие устройства схлопываются в одного
//     пользователя и разом упираются в freq cap.
//   - user.id — ID в пространстве конкретного SSP; без префикса партнёра
//     одинаковые строки разных SSP смешивались в одном счётчике/сегменте.
//     IFA, eids (UID2/ID5) и buyeruid (наш ID после cookie sync) глобальны
//     и остаются без префикса.
func deviceIDOf(req *BidRequest, partnerID string) string {
	if req.Device != nil && !isZeroID(req.Device.IFA) {
		return req.Device.IFA
	}
	if req.User != nil {
		// user.eids (UID2/ID5) — приоритетнее анонимного user.id.
		for _, eid := range req.User.EIDs {
			for _, uid := range eid.UIDs {
				if !isZeroID(uid.ID) {
					return uid.ID
				}
			}
		}
		if req.User.ID != "" {
			return "p:" + partnerID + ":" + req.User.ID
		}
		if req.User.BuyerUID != "" {
			return req.User.BuyerUID
		}
	}
	return ""
}

// isZeroID: пусто или только нули/дефисы (обнулённый рекламный ID).
func isZeroID(id string) bool {
	for _, r := range id {
		if r != '0' && r != '-' {
			return false
		}
	}
	return true
}

func impAdType(imp *Imp) string {
	extPush := false
	if len(imp.Ext) > 0 {
		var ext struct {
			Push     any    `json:"push"`
			AdFormat string `json:"ad_format"`
		}
		if json.Unmarshal(imp.Ext, &ext) == nil {
			extPush = ext.Push != nil || ext.AdFormat == "push"
		}
	}
	return targeting.ImpAdType(imp.Banner != nil, imp.Native != nil, imp.Video != nil, extPush)
}

// requestCats — категории площадки запроса: объединение cat, sectioncat, pagecat,
// content.cat и publisher.cat объектов site и app (OpenRTB 2.5), нормализованное
// и без дублей (targeting.CollectCats). Пусто — площадка тематику не передала.
func requestCats(req *BidRequest) []string {
	var lists [10][]string
	n := 0
	add := func(l []string) {
		if len(l) > 0 {
			lists[n] = l
			n++
		}
	}
	if s := req.Site; s != nil {
		add(s.Cat)
		add(s.SectionCat)
		add(s.PageCat)
		if s.Content != nil {
			add(s.Content.Cat)
		}
		if s.Publisher != nil {
			add(s.Publisher.Cat)
		}
	}
	if a := req.App; a != nil {
		add(a.Cat)
		add(a.SectionCat)
		add(a.PageCat)
		if a.Content != nil {
			add(a.Content.Cat)
		}
		if a.Publisher != nil {
			add(a.Publisher.Cat)
		}
	}
	return targeting.CollectCats(lists[:n]...)
}

// iabBlocked — есть ли среди категорий креатива запрещённая bcat (точно или
// по tier-1 родителю: bcat "IAB7" покрывает "IAB7-3"; "IAB7-3" не покрывает "IAB7").
// То же правило, что у таргетинга площадки (targeting.IABMatch).
func iabBlocked(bcat, creativeCats []string) bool {
	return targeting.IABIntersects(bcat, creativeCats)
}

// battrBlocked — креатив имеет атрибут, запрещённый в imp.banner|video.battr.
func battrBlocked(battr, attrs []int) bool {
	for _, a := range attrs {
		for _, b := range battr {
			if a == b {
				return true
			}
		}
	}
	return false
}

func typeMatches(c *feed.Candidate, adType string, imp *Imp) bool {
	if c.Type != adType {
		return false
	}
	// battr: запрещённые издателем атрибуты креатива (авто-звук, expandable…).
	switch {
	case imp.Banner != nil && len(imp.Banner.BAttr) > 0 && battrBlocked(imp.Banner.BAttr, c.Attrs):
		return false
	case imp.Video != nil && len(imp.Video.BAttr) > 0 && battrBlocked(imp.Video.BAttr, c.Attrs):
		return false
	}
	// Баннер: точный размер или формат из списка.
	if adType == "banner" && imp.Banner != nil && c.Width != nil && c.Height != nil {
		b := imp.Banner
		if b.W > 0 && b.H > 0 && (b.W == *c.Width && b.H == *c.Height) {
			return true
		}
		for _, f := range b.Format {
			if f.W == *c.Width && f.H == *c.Height {
				return true
			}
		}
		return b.W == 0 && len(b.Format) == 0 // размер не указан: пропускаем
	}
	return true
}

// feedTargetingToMatch — request-level часть таргетинга line item. Должна
// покрывать ВСЕ ключи, которые редактирует кабинет (frontend/components/targeting-editor.tsx):
// поле, не переданное сюда, молча игнорируется биддером.
func feedTargetingToMatch(t *feed.Targeting) *targeting.Targeting {
	m := &targeting.Targeting{
		GeoCountries: t.GeoCountries, GeoRegions: t.GeoRegions, GeoCities: t.GeoCities,
		DeviceTypes: t.DeviceTypes, OS: t.OS, Browsers: t.Browsers, Languages: t.Languages,
		ConnectionTypes: t.ConnectionTypes, IABCategories: t.IABCategories, IABBlock: t.IABBlock,
		DomainAllowlist: t.DomainAllowlist, DomainBlocklist: t.DomainBlocklist,
		AgeMin: t.AgeMin, AgeMax: t.AgeMax, Genders: t.Genders,
		Hours: t.Hours, Days: t.Days,
		TrafficTypes: t.TrafficTypes, Carriers: t.Carriers, OSVersionMin: t.OSVersionMin,
		AppBundlesBlock: t.AppBundlesBlock, AppBundlesAllow: t.AppBundlesAllow,
		PublisherBlock: t.PublisherBlock, PublisherAllow: t.PublisherAllow,
		KeywordsBlock: t.KeywordsBlock, KeywordsAllow: t.KeywordsAllow,
		IPRanges:   t.IPRanges,
		BlockCOPPA: t.BlockCOPPA, BlockGDPR: t.BlockGDPR, SkipDNT: t.SkipDNT,
		DeviceMakes: t.DeviceMakes, SChainRequired: t.SChainRequired,
		IABAllowUnknown: t.IABAllowUnknown, KeywordsMatch: t.KeywordsMatch, ContextMode: t.ContextMode,
	}
	m.UsePreparedKeywords(t.Keywords)
	return m
}

// feedImpTargeting — imp-level часть таргетинга line item.
func feedImpTargeting(t *feed.Targeting) *targeting.ImpTargeting {
	return &targeting.ImpTargeting{
		ViewabilityMin: t.ViewabilityMin, VideoPlacements: t.VideoPlacements, VideoProtocols: t.VideoProtocols,
		BannerPositions:  t.BannerPositions,
		InterstitialOnly: t.InterstitialOnly, ExcludeInterstitial: t.ExcludeInterstitial,
		RewardedOnly: t.RewardedOnly, SecureOnly: t.SecureOnly,
		VideoMinDuration: t.VideoMinDuration, VideoSkippableOnly: t.VideoSkippableOnly,
		DealIDs: t.DealIDs,
	}
}

// admomains — bid.adomain ровно из фида (паритет с rtb.py, F-4). AdvDomain —
// откат на время rolling deploy, пока старый backend не отдаёт поле adomain.
func admomains(c *feed.Candidate) []string {
	if d := strings.TrimSpace(c.ADomain); d != "" {
		return []string{d}
	}
	if d := strings.TrimSpace(c.AdvDomain); d != "" {
		return []string{d}
	}
	return nil
}

func roundPrice(p float64) float64 {
	return float64(int64(p*10000+0.5)) / 10000
}

// bidTypeName — bid_type для bidmeta: пустое значение фида = cpm (как
// `c.get("bid_type") or "cpm"` в rtb.py).
func bidTypeName(t string) string {
	if t == "" {
		return "cpm"
	}
	return t
}

// bidCPCMeta — bid_cpc для bidmeta: null для CPM (Python пишет None).
func bidCPCMeta(cpc float64) any {
	if cpc <= 0 {
		return nil
	}
	return roundPrice(cpc)
}
