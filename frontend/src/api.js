// Cliente da API.
// - Dev: VITE_API_URL vazio → caminho relativo /api (proxy do Vite → backend:8000).
// - Produção (Netlify): VITE_API_URL = URL do backend (Render) → chamada DIRETA
//   (evita o timeout do proxy do Netlify nas buscas longas).
const BASE = import.meta.env.VITE_API_URL || "";

const espera = (ms) => new Promise((ok) => setTimeout(ok, ms));

// Erro de REDE (servidor dormindo/acordando, sem internet) — o fetch só diz
// "TypeError: Failed to fetch". Tenta de novo (o Render free leva ~30-50s p/
// acordar) e, se não der, devolve uma mensagem que a pessoa entende.
const MSG_REDE = "Não consegui falar com o servidor (ele pode estar acordando). Tente de novo em alguns segundos.";

async function req(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  const token = localStorage.getItem("carprice.token");
  if (token) headers.Authorization = `Bearer ${token}`;
  const metodo = (opts.method || "GET").toUpperCase();
  // GET e a busca são seguros p/ repetir; o resto (salvar/excluir) não.
  const tentativas = metodo === "GET" || path === "/api/search" ? 3 : 1;
  let r;
  for (let i = 0; i < tentativas; i++) {
    try {
      r = await fetch(BASE + path, { ...opts, headers });
      break;
    } catch {
      if (i === tentativas - 1) throw new Error(MSG_REDE);
      await espera(5000 * (i + 1));
    }
  }
  if (!r.ok) {
    let msg = `erro ${r.status}`;
    try { msg = (await r.json()).detail || msg; } catch { /* sem corpo */ }
    if (typeof msg !== "string") msg = `erro ${r.status}`;
    const e = new Error(msg);
    e.status = r.status; // quem chama distingue 401 (sessão) de 503 (banco fora)
    throw e;
  }
  return r.status === 204 ? null : r.json();
}

// Acorda o backend assim que o site abre (o Render free hiberna quando ocioso).
export function acordarServidor() {
  fetch(BASE + "/api/health").catch(() => {});
}

export const api = {
  listMonitors: () => req("/api/monitors"),
  createMonitor: (data) => req("/api/monitors", { method: "POST", body: JSON.stringify(data) }),
  updateMonitor: (id, data) => req(`/api/monitors/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
  deleteMonitor: (id) => req(`/api/monitors/${id}`, { method: "DELETE" }),

  search: (criterios) => req("/api/search", { method: "POST", body: JSON.stringify(criterios) }),

  scrapeLogs: () => req("/api/scrape-logs"),
  runScrape: () => req("/api/scrape/run", { method: "POST" }),
  scrapeStatus: () => req("/api/scrape/status"),

  fipeMarcas: () => req("/api/fipe/marcas"),
  fipeModelos: (marca) => req(`/api/fipe/modelos?marca=${encodeURIComponent(marca)}`),
  fipeVersoes: (marca, modelo) =>
    req(`/api/fipe/versoes?marca=${encodeURIComponent(marca)}&modelo=${encodeURIComponent(modelo)}`),

  estados: () => req("/api/localidades/estados"),
  municipios: (uf) => req(`/api/localidades/municipios?uf=${encodeURIComponent(uf)}`),

  // auth
  register: (nome, email, senha) => req("/api/auth/register", { method: "POST", body: JSON.stringify({ nome, email, senha }) }),
  login: (email, senha) => req("/api/auth/login", { method: "POST", body: JSON.stringify({ email, senha }) }),
  me: () => req("/api/auth/me"),
  updateMe: (data) => req("/api/auth/me", { method: "PATCH", body: JSON.stringify(data) }),
  alerts: () => req("/api/account/alerts"),
  // conta (carros salvos + histórico) — exigem login
  savedList: () => req("/api/account/saved"),
  savedAdd: (url, dados) => req("/api/account/saved", { method: "POST", body: JSON.stringify({ url, dados }) }),
  savedRemove: (url) => req(`/api/account/saved?url=${encodeURIComponent(url)}`, { method: "DELETE" }),
  historyList: () => req("/api/account/history"),
  historyAdd: (criterios, filtro, total, label) => req("/api/account/history", { method: "POST", body: JSON.stringify({ criterios, filtro, total, label }) }),
  historyRemove: (id) => req(`/api/account/history/${id}`, { method: "DELETE" }),
  historyClear: () => req("/api/account/history", { method: "DELETE" }),

  portals: () => req("/api/settings/portals"),
  togglePortal: (slug, ativo) => req(`/api/settings/portals/${slug}?ativo=${ativo}`, { method: "PATCH" }),
  scoreParams: () => req("/api/settings/score"),
  saveScore: (valor_json) => req("/api/settings/score", { method: "PUT", body: JSON.stringify({ valor_json }) }),
};
