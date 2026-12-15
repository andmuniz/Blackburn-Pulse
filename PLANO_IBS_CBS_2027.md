# Planejamento Tributário 2027 — Transição IBS / CBS (Enel SP)

> [!NOTE]
> Documento de planejamento técnico para adaptar o **Blackburn-Pulse** à entrada da **CBS** e do **IBS** a partir de **janeiro de 2027**, preservando **100%** dos cálculos, PDFs e relatórios históricos de **2026** sem quebra de compatibilidade.

---

## 1. Cenário Tributário Esperado em Janeiro/2027 (Energia Elétrica)

Com base no cronograma da Reforma Tributária (EC 132/2023 e LC 214/2025):

| Tributo | Situação até Dez/2026 | Situação a partir de Jan/2027 | Incidência Esperada |
| :--- | :--- | :--- | :--- |
| **PIS / COFINS** | Vigente (`~0,60%–0,90%` e `~2,75%–4,20%`) | **Extinto** em 01/01/2027 | Por dentro (até 2026) |
| **CBS** (Federal) | Não existe | **Entra em vigor** substituindo PIS/COFINS | **Por fora** (IVA Dual federal) |
| **IBS** (Estadual/Municipal) | Não existe | **Fase de teste (`0,1%`)** | **Por fora** (IVA Dual subnacional) |
| **ICMS** (Estadual SP) | Progressivo (`0%` / `12%` / `18%`) | **Mantido integralmente** (redução gradual inicia só em 2029) | Por dentro (enquanto vigorar) |
| **COSIP / CIP** & **Bandeiras ANEEL** | Vigentes | **Mantidos** | Taxa fixa municipal / adicional por kWh |

> [!IMPORTANT]
> Como o ciclo que abre em **02/12/2026** e fecha no início de **01/2027** cruza a virada do ano, o sistema deve suportar **ambos os regimes lado a lado** (`legado_2026` e `reforma_2027`), escolhidos por ciclo/fatura — nunca sobrescrevendo a lógica de 2026.

---

## 2. Arquitetura Proposta (Dual-Regime Retrocompatível)

### 2.1 Banco de Dados (`app/core/database.py`)
* **`configuracoes`:** adicionar chaves padrão sem remover as atuais:
  * `cbs` (REAL, padrão inicial `0.0`)
  * `ibs` (REAL, padrão inicial `0.1` ou `0.0` conforme exibição da fatura)
* **`configuracoes_texto`:** adicionar:
  * `regime_tributario`: `"legado_2026"` (padrão atual) ou `"reforma_2027"`.
* **`faturas_historico`:** nenhuma migração destrutiva de colunas necessária; `detalhes_json` e `tarifas_snapshot` passam a gravar `regime_tributario`, `cbs_pct`, `ibs_pct`, `val_cbs` e `val_ibs`.

### 2.2 Motor de Cálculo (`app/services/energia_service.py`)
* Refatorar `calcular_custo(consumo_kwh, config)` para despachar conforme `regime_tributario`:
  * **`legado_2026`:** preserva exatamente o cálculo atual (`bruto_total / (1 - (icms + pis + cofins)) + cosip`).
  * **`reforma_2027`:**
    1. Calcula `bruto_total = (consumo_kwh * tarifa) + (consumo_kwh * tarifa_bandeira)`.
    2. Aplica **ICMS progressivo** (enquanto vigente em 2027–2032, respeitando as faixas de 90/200 kWh configuradas).
    3. Calcula **CBS (%)** e **IBS (%)** **por fora** (sem compor a própria base), conforme a regra final exibida na conta da Enel SP em jan/2027.
    4. Soma `cosip` para compor `total`.
* Manter chaves consistentes no retorno (`val_cbs`, `val_ibs`, `cbs_pct`, `ibs_pct`, `val_pis`, `val_cofins`, `regime_tributario`) para consumo uniforme pelas rotas e gráficos.

### 2.3 API & Geração de PDF (`app/routes/api/energia.py` e `app/routes/api/analytics.py`)
* **`POST /api/config/tarifas`:** aceitar `regime_tributario`, `cbs`, `ibs` (além de `tarifa`, `icms`, `pis`, `cofins`, `cosip`, `bandeira_tipo`).
* **`fechar_fatura()` e `editar_fatura()`:**
  * Salvar `regime_tributario`, `cbs` e `ibs` no `tarifas_snapshot`.
  * Registrar alterações de `Regime`, `CBS` e `IBS` em `historico_alteracoes`.
* **`gerar_pdf()` (`/gerar-pdf` e `/gerar-pdf/{fatura_id}`):**
  * Ler `regime_tributario` diretamente do `detalhes_json` da fatura (ou da config atual no demonstrativo em aberto).
  * Se `"legado_2026"`: exibir **PIS / COFINS Federal** e Base "Por Dentro" exatamente como hoje.
  * Se `"reforma_2027"`: exibir linhas separadas para **CBS Federal (%)**, **IBS Estadual/Municipal (%)** e **ICMS Estadual (%)**, deixando explícito o que é cálculo *por dentro* vs *por fora*.
* **`/api/analytics/dados`:**
  * Normalizar coluna de tributos federais/subnacionais na tabela consolidada e CSV mantendo compatibilidade com os dados históricos.

### 2.4 Interface Web (`templates/index.html`, `templates/analytics.html`, `templates/manual.html`)
* **Painel `#form-tarifas` (`index.html`):**
  * Adicionar seletor **Modelo Tributário** (`PIS/COFINS + ICMS (até 2026)` vs `CBS + IBS + ICMS (Reforma 2027)`).
  * Alternar dinamicamente os campos de entrada (`PIS (%)` / `COFINS (%)` ↔ `CBS (%)` / `IBS (%)`) mantendo **Tarifa Base**, **ICMS Progressivo** e **COSIP**.
* **Modais de Correção (`index.html` e `analytics.html`):**
  * Exibir os campos de **CBS / IBS** ou **PIS / COFINS** de acordo com o `regime_tributario` da fatura selecionada, permitindo corrigir tanto contas antigas de 2026 quanto contas novas de 2027.
* **Manuais (`MANUAL_Blackburn-Pulse.md` e `templates/manual.html`):**
  * Documentar a virada de regime tributário e o passo a passo para trocar de `legado_2026` para `reforma_2027` na chegada da conta de janeiro/2027.

---

## 3. Pontos a Conferir na 1ª Fatura Real de Janeiro/2027 (Enel SP)

Antes de codificar e ativar a mudança em janeiro, validar na **primeira conta emitida pela Enel SP em 2027**:

1. **Base exata da CBS e do IBS na fatura:** se a Enel aplica `CBS %` e `IBS %` sobre o **valor líquido da energia + bandeira** ou sobre o **valor já com ICMS embutido** (e se o `0,1%` do IBS aparecerá cobrado na fatura residencial ou compensado/dispensado na fase de teste).
2. **Transição de ciclos mistos (dez/2026 → jan/2027):** verificar se a conta fechada no início de janeiro (`02/12/2026` a `02/01/2027`) ainda vem em PIS/COFINS ou já entra parcialmente/totalmente em CBS/IBS.
3. **Alíquota efetiva da CBS / redução setorial:** confirmar na nota fiscal da conta qual alíquota a Enel SP discriminou para energia elétrica residencial B1.
4. **Faixas de ICMS SP:** confirmar se permanecem `0%` (até `90 kWh`), `12%` (`91–200 kWh`) e `18%` (`> 200 kWh`) no início de 2027.

---

## 4. Ordem de Execução em Janeiro/2027

1. Coletar 1 foto/PDF da 1ª conta Enel SP com CBS/IBS.
2. Implementar `regime_tributario` + `cbs`/`ibs` em `database.py` e `energia_service.py` com testes unitários comparando centavo a centavo com a conta real da Enel.
3. Atualizar `/api/config/tarifas`, `/api/faturas/fechar`, `/api/faturas/{id}/editar`, `/gerar-pdf` e `/api/analytics/dados`.
4. Atualizar UI (`index.html`, `analytics.html`) e manuais (`manual.html`, `MANUAL_Blackburn-Pulse.md`), mantendo o switch `legado_2026` intacto para histórico.
