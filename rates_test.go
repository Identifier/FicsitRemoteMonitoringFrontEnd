package main

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// Every rate the page's scripts ask for is one rates.go hands them, above 0, and every list with a rate of its own is one FRM has.
func TestRates(t *testing.T) {
	w := httptest.NewRecorder()
	route(w, httptest.NewRequest("GET", "/js/rates.js", nil))
	_, s, _ := strings.Cut(w.Body.String(), "const RATES = ")
	var rates map[string]float64
	if err := json.Unmarshal([]byte(strings.TrimSuffix(strings.TrimSpace(s), ";")), &rates); err != nil {
		t.Fatal(err, w.Body.String())
	}
	files, _ := filepath.Glob("js/*.js")
	used := 0
	for _, f := range files {
		b, _ := os.ReadFile(f)
		for _, m := range regexp.MustCompile(`\bRATES\.(\w+)`).FindAllStringSubmatch(string(b), -1) {
			used++
			if rates[m[1]] <= 0 {
				t.Errorf("%s: no RATES.%s", f, m[1])
			}
		}
	}
	if used == 0 {
		t.Error("no script uses RATES")
	}
	for ep := range cacheFor {
		if !allowed[ep] {
			t.Errorf("no such list: %s", ep)
		}
	}
}
