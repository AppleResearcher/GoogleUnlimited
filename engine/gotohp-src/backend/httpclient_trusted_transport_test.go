package backend

import (
	"crypto/tls"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// Exercise only local HTTPS with a trusted test certificate and no credentials.
func TestTrustedLocalTransportCompatibility(t *testing.T) {
	for _, h2 := range []bool{false, true} {
		name := "HTTP1"
		if h2 {
			name = "HTTP2"
		}
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/redirect" {
					http.Redirect(w, r, "/ok", 302)
					return
				}
				_, _ = io.WriteString(w, "synthetic")
			}))
			srv.EnableHTTP2 = h2
			srv.StartTLS()
			defer srv.Close()
			original := http.DefaultTransport
			defer func() { http.DefaultTransport = original }()
			tr := srv.Client().Transport.(*http.Transport).Clone()
			tr.Proxy = nil
			tr.ForceAttemptHTTP2 = h2
			tr.TLSClientConfig.MinVersion = tls.VersionTLS12
			http.DefaultTransport = tr
			c, err := NewHTTPClientWithProxy("")
			if err != nil {
				t.Fatal("client creation failed")
			}
			defer c.CloseIdleConnections()
			c.Timeout = 2 * time.Second
			cfg := c.Transport.(*http.Transport).TLSClientConfig
			if cfg.InsecureSkipVerify || cfg.MinVersion != tls.VersionTLS12 {
				t.Fatal("TLS policy changed")
			}
			for _, path := range []string{"/ok", "/redirect"} {
				r, err := c.Get(srv.URL + path)
				if err != nil {
					t.Fatal("local trusted connection failed")
				}
				b, err := io.ReadAll(r.Body)
				r.Body.Close()
				if err != nil || string(b) != "synthetic" || r.StatusCode != 200 || r.TLS == nil || len(r.TLS.VerifiedChains) == 0 {
					t.Fatal("unexpected local response")
				}
				if h2 != (r.ProtoMajor == 2) {
					t.Fatal("unexpected HTTP protocol")
				}
			}
		})
	}
}
