// Command mock is a fake LLM provider for benchmarks and integration tests.
//
// It speaks the OpenAI chat completions, Anthropic messages, and Gemini formats. A stream sends
// -chunks chunks, -interval apart, and each chunk's text is "ts:<unix nanoseconds>;" so the load
// generator can measure the delay of every token.
//
// The model name picks a failure mode, so one mock serves every test:
//
//	...-429      429 with Retry-After: 1
//	...-500      500
//	...-slow     waits 3 s before sending headers
//	...-cut      streams 5 chunks, then drops the connection
//	...-errevent sends 200, then an error event and no chunks
//
// GET /_mock/last returns the last request it saw (path, headers, body) as JSON, and
// GET /_mock/hits returns request counts per model. Both exist for integration tests.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net/http"
	"strings"
	"sync"
	"time"
)

var (
	chunks   = flag.Int("chunks", 50, "chunks per stream")
	interval = flag.Duration("interval", 20*time.Millisecond, "time between chunks")
)

type seen struct {
	Path    string            `json:"path"`
	Headers map[string]string `json:"headers"`
	Body    string            `json:"body"`
}

var (
	mu   sync.Mutex
	last seen
	hits = map[string]int{}
)

type request struct {
	Model         string `json:"model"`
	Stream        bool   `json:"stream"`
	StreamOptions *struct {
		IncludeUsage bool `json:"include_usage"`
	} `json:"stream_options"`
}

// read decodes the body, records it, and returns the model and stream flag.
func read(r *http.Request) (request, []byte) {
	b, _ := io.ReadAll(r.Body)
	var q request
	_ = json.Unmarshal(b, &q)
	h := map[string]string{}
	for k, v := range r.Header {
		h[strings.ToLower(k)] = strings.Join(v, ",")
	}
	mu.Lock()
	last = seen{Path: r.URL.RequestURI(), Headers: h, Body: string(b)}
	hits[q.Model]++
	mu.Unlock()
	return q, b
}

// fail writes an error reply when the model name asks for one, and reports whether it did.
func fail(w http.ResponseWriter, model string) bool {
	switch {
	case strings.HasSuffix(model, "-429"):
		w.Header().Set("Retry-After", "1")
		http.Error(w, `{"error":{"message":"rate limited by mock","type":"rate_limit_error"}}`, 429)
		return true
	case strings.HasSuffix(model, "-500"):
		http.Error(w, `{"error":{"message":"mock is broken","type":"server_error"}}`, 500)
		return true
	case strings.HasSuffix(model, "-slow"):
		time.Sleep(3 * time.Second)
	}
	return false
}

// cut drops the client connection without finishing the HTTP response.
func cut(w http.ResponseWriter) {
	if hj, ok := w.(http.Hijacker); ok {
		if c, _, err := hj.Hijack(); err == nil {
			c.Close()
		}
	}
}

func sse(w http.ResponseWriter) http.Flusher {
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(200)
	return w.(http.Flusher)
}

func openai(w http.ResponseWriter, r *http.Request) {
	q, _ := read(r)
	if fail(w, q.Model) {
		return
	}
	if !q.Stream {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"id":"chatcmpl-mock","object":"chat.completion","created":1,"model":"mock","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}`)
		return
	}
	f := sse(w)
	if strings.HasSuffix(q.Model, "-errevent") {
		fmt.Fprint(w, "data: {\"error\":{\"message\":\"overloaded\",\"type\":\"server_error\"}}\n\n")
		f.Flush()
		return
	}
	n := *chunks
	if strings.HasSuffix(q.Model, "-cut") {
		n = 5
	}
	t := time.NewTicker(*interval)
	defer t.Stop()
	for i := 0; i < n; i++ {
		fmt.Fprintf(w, "data: {\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"mock\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ts:%d;\"},\"finish_reason\":null}]}\n\n", time.Now().UnixNano())
		f.Flush()
		<-t.C
	}
	if strings.HasSuffix(q.Model, "-cut") {
		cut(w)
		return
	}
	fmt.Fprint(w, "data: {\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"mock\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n")
	if q.StreamOptions != nil && q.StreamOptions.IncludeUsage {
		fmt.Fprintf(w, "data: {\"id\":\"chatcmpl-mock\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"mock\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":%d,\"total_tokens\":%d}}\n\n", n, n+10)
	}
	fmt.Fprint(w, "data: [DONE]\n\n")
}

func anthropic(w http.ResponseWriter, r *http.Request) {
	q, _ := read(r)
	if fail(w, q.Model) {
		return
	}
	if !q.Stream {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"id":"msg_mock","type":"message","role":"assistant","model":"claude-mock","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":10,"output_tokens":2}}`)
		return
	}
	f := sse(w)
	if strings.HasSuffix(q.Model, "-errevent") {
		fmt.Fprint(w, "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n")
		f.Flush()
		return
	}
	fmt.Fprint(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_mock\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-mock\",\"content\":[],\"stop_reason\":null,\"stop_sequence\":null,\"usage\":{\"input_tokens\":10,\"output_tokens\":1}}}\n\n")
	fmt.Fprint(w, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n")
	n := *chunks
	if strings.HasSuffix(q.Model, "-cut") {
		n = 5
	}
	t := time.NewTicker(*interval)
	defer t.Stop()
	for i := 0; i < n; i++ {
		fmt.Fprintf(w, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ts:%d;\"}}\n\n", time.Now().UnixNano())
		f.Flush()
		<-t.C
	}
	if strings.HasSuffix(q.Model, "-cut") {
		cut(w)
		return
	}
	fmt.Fprint(w, "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n")
	fmt.Fprintf(w, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":%d}}\n\n", n)
	fmt.Fprint(w, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
}

// gemini serves /v1beta/models/{model}:generateContent and :streamGenerateContent?alt=sse.
func gemini(w http.ResponseWriter, r *http.Request) {
	read(r)
	rest := strings.TrimPrefix(r.URL.Path, "/v1beta/models/")
	model, method, _ := strings.Cut(rest, ":")
	mu.Lock()
	hits[model]++
	mu.Unlock()
	if fail(w, model) {
		return
	}
	usage := `"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":%d,"totalTokenCount":%d}`
	if method == "generateContent" {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP","index":0}],`+usage+`,"modelVersion":"gemini-mock"}`, 2, 12)
		return
	}
	f := sse(w)
	n := *chunks
	t := time.NewTicker(*interval)
	defer t.Stop()
	for i := 0; i < n; i++ {
		fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ts:%d;\"}]},\"index\":0}],\"modelVersion\":\"gemini-mock\"}\r\n\r\n", time.Now().UnixNano())
		f.Flush()
		<-t.C
	}
	fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\"}]},\"finishReason\":\"STOP\",\"index\":0}],"+usage+",\"modelVersion\":\"gemini-mock\"}\r\n\r\n", n, n+10)
}

func embeddings(w http.ResponseWriter, r *http.Request) {
	q, _ := read(r)
	if fail(w, q.Model) {
		return
	}
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprint(w, `{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2,0.3]}],"model":"mock","usage":{"prompt_tokens":4,"total_tokens":4}}`)
}

func responses(w http.ResponseWriter, r *http.Request) {
	q, _ := read(r)
	if fail(w, q.Model) {
		return
	}
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprint(w, `{"id":"resp_mock","object":"response","status":"completed","model":"mock","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":10,"output_tokens":2,"total_tokens":12}}`)
}

func main() {
	addr := flag.String("addr", "127.0.0.1:9100", "listen address")
	cert := flag.String("tls-cert", "", "serve TLS with this certificate (PEM)")
	key := flag.String("tls-key", "", "private key for -tls-cert")
	flag.Parse()

	mux := http.NewServeMux()
	mux.HandleFunc("/v1/chat/completions", openai)
	mux.HandleFunc("/chat/completions", openai)
	mux.HandleFunc("/v1beta/openai/chat/completions", openai) // Gemini's OpenAI-compatible path
	mux.HandleFunc("/v1/messages", anthropic)
	mux.HandleFunc("/v1/embeddings", embeddings)
	mux.HandleFunc("/embeddings", embeddings)
	mux.HandleFunc("/v1/responses", responses)
	mux.HandleFunc("/responses", responses)
	mux.HandleFunc("/v1beta/models/", gemini)
	mux.HandleFunc("/_mock/last", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		json.NewEncoder(w).Encode(last)
	})
	mux.HandleFunc("/_mock/hits", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		json.NewEncoder(w).Encode(hits)
	})
	mux.HandleFunc("/_mock/reset", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		hits = map[string]int{}
		last = seen{}
		mu.Unlock()
	})
	srv := &http.Server{Addr: *addr, Handler: mux}
	if *cert != "" {
		log.Fatal(srv.ListenAndServeTLS(*cert, *key))
	}
	log.Fatal(srv.ListenAndServe())
}
