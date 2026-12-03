package backend

import (
 "net/http"
 "net/http/httptest"
 "testing"
)

func TestRejectUntrustedTLS(t *testing.T) {
 server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
  t.Error("Untrusted certificate was accepted")
  w.WriteHeader(200)
 }))
 defer server.Close()
 for _, proxy := range []string{"", server.URL} {
  c, err := NewHTTPClientWithProxy(proxy)
  if err != nil {t.Fatal(err)}
  tr:=c.Transport.(*http.Transport)
  if tr.TLSClientConfig==nil || tr.TLSClientConfig.InsecureSkipVerify {t.Fatal("TLS verification not enforced")}
  resp,err:=c.Get(server.URL)
  if resp!=nil {resp.Body.Close()}
  if err==nil {t.Fatal("expected untrusted certificate error")}
 }
}
func TestNilTLSConfig(t *testing.T) {
 orig:=http.DefaultTransport
 http.DefaultTransport=&http.Transport{}
 defer func(){http.DefaultTransport=orig}()
 c,err:=NewHTTPClientWithProxy("")
 if err!=nil {t.Fatal(err)}
 if c.Transport.(*http.Transport).TLSClientConfig==nil {t.Fatal("missing config")}
}
