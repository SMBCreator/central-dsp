package rtb

import (
	"encoding/json"
	"net/http"
	"os"
	"reflect"
	"testing"
)

type adomainCase struct {
	Name      string  `json:"name"`
	AdvDomain *string `json:"adv_domain"`
	ClickURL  *string `json:"click_url"`
	Expected  *string `json:"expected"`
}

func loadADomainCases(t *testing.T) []adomainCase {
	t.Helper()
	raw, err := os.ReadFile("testdata/adomain_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var f struct {
		Cases []adomainCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if len(f.Cases) == 0 {
		t.Fatal("no adomain vectors")
	}
	return f.Cases
}

func bidADomain(t *testing.T, candidateJSON string) []string {
	t.Helper()
	snap := testSnapshot()
	c := &snap.Candidates[0]
	c.AdvDomain, c.ClickURL, c.ADomain = "", "", ""
	if err := json.Unmarshal([]byte(candidateJSON), c); err != nil {
		t.Fatal(err)
	}
	if c.ClickURL == "" {
		c.ClickURL = "https://adv.example/promo" // креатив должен остаться ставимым; adomain от него не зависит
	}
	w := doBid(t, newTestHandler(snap), `{"id":"r-adomain","imp":[{"id":"1","banner":{"w":300,"h":250}}]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("want 200, got %d: %s", w.Code, w.Body.String())
	}
	var resp struct {
		SeatBid []struct {
			Bid []struct {
				ADomain []string `json:"adomain"`
			} `json:"bid"`
		} `json:"seatbid"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	return resp.SeatBid[0].Bid[0].ADomain
}

// F-4, паритет с rtb.py: Go кладёт в bid.adomain ровно поле фида `adomain`, которое
// backend вычисляет effective_adomain (те же векторы — backend/tests/test_adomain.py).
func TestADomainParity(t *testing.T) {
	for _, tc := range loadADomainCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			// Кандидат таким, каким его отдаёт /rtb-feed/campaigns. click_url вектора не
			// подставляем: Go не ставит на небезопасную ссылку (отдельная проверка), а
			// adomain в Go от неё не зависит — только от поля фида.
			feedCandidate, _ := json.Marshal(map[string]any{"adv_domain": tc.AdvDomain, "adomain": tc.Expected})
			got := bidADomain(t, string(feedCandidate))
			var want []string
			if tc.Expected != nil {
				want = []string{*tc.Expected}
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("adomain: want %v, got %v", want, got)
			}
		})
	}
}

// Rolling deploy: старый backend ещё не отдаёт поле adomain — прежнее поведение (adv_domain).
func TestADomainFallbackWithoutFeedField(t *testing.T) {
	if got := bidADomain(t, `{"adv_domain":" brand.ru ","click_url":"https://x.other.com/"}`); !reflect.DeepEqual(got, []string{"brand.ru"}) {
		t.Fatalf("want [brand.ru], got %v", got)
	}
	if got := bidADomain(t, `{"adv_domain":"","click_url":"https://x.other.com/"}`); got != nil {
		t.Fatalf("no adv_domain and no feed adomain: want none, got %v", got)
	}
}
