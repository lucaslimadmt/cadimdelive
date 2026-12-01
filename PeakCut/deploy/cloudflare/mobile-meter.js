function modalUsageCard(usage) {
  if (!usage) return "";
  const usd = new Intl.NumberFormat("pt-BR", {style: "currency", currency: "USD"});
  const hasUsage = Number.isFinite(usage.used) && Number.isFinite(usage.limit);
  const percent = hasUsage ? 100 * usage.used / usage.limit : 0;
  const remaining = hasUsage ? Math.max(0, usage.limit - usage.used) : 0;
  const time = usage.updated_at ? new Date(usage.updated_at * 1000).toLocaleString("pt-BR") : "";
  const status = usage.available ? (time ? `Consultado em ${time} · O faturamento pode ter atraso` : "")
    : (time ? `Consulta indisponível · Último valor em ${time}` : "Consumo indisponível");
  return `<section class="card" style="margin-bottom:16px">
    <div class="card-head"><div><h2>Créditos do Modal</h2><p class="sub">${esc(status)}</p></div>
    <a href="https://modal.com/settings" target="_blank" rel="noopener" class="btn sm">Abrir Modal</a></div>
    ${hasUsage ? `<div><strong>${percent.toLocaleString("pt-BR", {maximumFractionDigits: 1})}% usado</strong>
      · ${usd.format(usage.used)} de ${usd.format(usage.limit)} <span>· Saldo até o limite ${usd.format(remaining)}</span></div>
      <progress style="width:100%;accent-color:var(--brand)" value="${Math.min(100, percent)}" max="100" aria-label="Uso do limite mensal do Modal"></progress>` : ""}
  </section>`;
}
