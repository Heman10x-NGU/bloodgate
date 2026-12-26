// Command load holds -c clients busy against one URL for -d and reports what it measured.
//
// For streams it compares each chunk's send time (the mock writes "ts:<unix ns>;" into every
// chunk) with its arrival time, which gives the delay of every token. It also reports time to
// first token, requests per second, and errors. With -json it prints one JSON object.
package main

import (
	"bufio"
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type result struct {
	Name     string  `json:"name"`
	Clients  int     `json:"clients"`
	OK       int     `json:"ok"`
	Failed   int     `json:"failed"`
	RPS      float64 `json:"rps"`
	Samples  int     `json:"samples"`
	P50us    float64 `json:"p50_us"`
	P90us    float64 `json:"p90_us"`
	P99us    float64 `json:"p99_us"`
	P999us   float64 `json:"p999_us"`
	TTFT50us float64 `json:"ttft_p50_us"`
	TTFT99us float64 `json:"ttft_p99_us"`
	FirstErr string  `json:"first_error,omitempty"`
	Gateway  string  `json:"gateway_header,omitempty"`
}

// pct returns the p-th quantile of sorted nanosecond samples, in microseconds.
func pct(v []int64, p float64) float64 {
	if len(v) == 0 {
		return -1
	}
	return float64(v[int(float64(len(v)-1)*p)]) / 1e3
}

type worker struct {
	delays, ttft []int64
	ok, failed   int
	err, gateway string
}

func main() {
	url := flag.String("url", "", "target URL")
	key := flag.String("key", "sk-test", "bearer token")
	clients := flag.Int("c", 200, "concurrent clients")
	dur := flag.Duration("d", 8*time.Second, "how long to run")
	stream := flag.Bool("stream", true, "request a stream")
	model := flag.String("model", "mock", "model name")
	name := flag.String("name", "", "label for the result")
	asJSON := flag.Bool("json", false, "print JSON")
	ca := flag.String("ca", "", "trust this CA (PEM file) for https URLs")
	flag.Parse()

	tr := &http.Transport{MaxIdleConns: 8192, MaxIdleConnsPerHost: 8192, DisableCompression: true}
	if *ca != "" {
		pem, err := os.ReadFile(*ca)
		if err != nil {
			fmt.Fprintf(os.Stderr, "read CA: %v\n", err)
			os.Exit(2)
		}
		pool := x509.NewCertPool()
		pool.AppendCertsFromPEM(pem)
		tr.TLSClientConfig = &tls.Config{RootCAs: pool}
	}
	cl := &http.Client{Transport: tr}
	body := []byte(fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":64,"messages":[{"role":"user","content":"hello"}]}`, *model, *stream))

	end := time.Now().Add(*dur)
	start := time.Now()
	ws := make([]worker, *clients)
	var wg sync.WaitGroup
	for i := range ws {
		wg.Add(1)
		go func(i int, w *worker) {
			defer wg.Done()
			// Start streams gradually: macOS caps the accept queue at 128.
			if *stream {
				time.Sleep(time.Duration(i) * 500 * time.Millisecond / time.Duration(*clients))
			}
			for time.Now().Before(end) {
				t0 := time.Now()
				req, _ := http.NewRequest("POST", *url, bytes.NewReader(body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+*key)
				req.Header.Set("x-api-key", *key)
				req.Header.Set("anthropic-version", "2023-06-01")
				r, err := cl.Do(req)
				if err != nil {
					w.failed++
					w.err = err.Error()
					time.Sleep(50 * time.Millisecond)
					continue
				}
				if g := r.Header.Get("x-litellm-gateway"); g != "" {
					w.gateway = g
				}
				if r.StatusCode != 200 {
					x, _ := io.ReadAll(r.Body)
					r.Body.Close()
					w.failed++
					w.err = fmt.Sprintf("%d %s", r.StatusCode, x[:min(len(x), 200)])
					time.Sleep(50 * time.Millisecond)
					continue
				}
				if !*stream {
					io.Copy(io.Discard, r.Body)
					r.Body.Close()
					w.delays = append(w.delays, time.Since(t0).Nanoseconds())
					w.ok++
					continue
				}
				rd := bufio.NewReaderSize(r.Body, 65536)
				first, done := true, false
				for {
					ln, err := rd.ReadString('\n')
					if err != nil {
						break
					}
					if k := strings.Index(ln, "ts:"); k >= 0 {
						now := time.Now()
						if e := strings.IndexByte(ln[k:], ';'); e > 3 {
							if sent, err := strconv.ParseInt(ln[k+3:k+e], 10, 64); err == nil {
								w.delays = append(w.delays, now.UnixNano()-sent)
							}
						}
						if first {
							w.ttft = append(w.ttft, now.Sub(t0).Nanoseconds())
							first = false
						}
					}
					if strings.HasPrefix(ln, "data: [DONE]") || strings.Contains(ln, `"message_stop"`) || strings.Contains(ln, `"finishReason":"STOP"`) {
						done = true
					}
				}
				r.Body.Close()
				if done {
					w.ok++
				} else {
					w.failed++
					w.err = "stream ended without a final event"
				}
			}
		}(i, &ws[i])
	}
	wg.Wait()
	elapsed := time.Since(start).Seconds()

	var delays, ttft []int64
	res := result{Name: *name, Clients: *clients}
	for _, w := range ws {
		delays = append(delays, w.delays...)
		ttft = append(ttft, w.ttft...)
		res.OK += w.ok
		res.Failed += w.failed
		if w.err != "" {
			res.FirstErr = w.err
		}
		if w.gateway != "" {
			res.Gateway = w.gateway
		}
	}
	sort.Slice(delays, func(a, b int) bool { return delays[a] < delays[b] })
	sort.Slice(ttft, func(a, b int) bool { return ttft[a] < ttft[b] })
	res.RPS = float64(res.OK) / elapsed
	res.Samples = len(delays)
	res.P50us, res.P90us, res.P99us, res.P999us = pct(delays, .5), pct(delays, .9), pct(delays, .99), pct(delays, .999)
	res.TTFT50us, res.TTFT99us = pct(ttft, .5), pct(ttft, .99)
	if *asJSON {
		json.NewEncoder(os.Stdout).Encode(res)
		return
	}
	fmt.Printf("%-22s c=%-4d ok=%-6d failed=%-4d rps=%-8.0f samples=%-7d us p50=%.0f p90=%.0f p99=%.0f p999=%.0f | ttft p50=%.0f p99=%.0f %s\n",
		res.Name, res.Clients, res.OK, res.Failed, res.RPS, res.Samples, res.P50us, res.P90us, res.P99us, res.P999us, res.TTFT50us, res.TTFT99us, res.FirstErr)
}
