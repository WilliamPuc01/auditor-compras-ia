# Auditor de Compras IA

Auditoria automática de faturas de fornecedores para times de **Procurement/Compras**:
detecta cobranças duplicadas, aumentos de preço fora do histórico e divergências de total
com **SQL determinístico**, usa **IA apenas onde a regra não resolve** (faturas sem categoria)
e entrega o resultado onde Compras já trabalha: **Excel** e **Power BI**.

> FastAPI · SQLAlchemy 2 · SQLite/PostgreSQL · Pydantic v2 · openpyxl · Anthropic API (opcional) · pytest

---

## 1. Problema de negócio

Em Compras, o vazamento de dinheiro raramente é fraude sofisticada. É operacional:

- **a mesma fatura paga duas vezes**, reemitida com outro número dias depois;
- **um reajuste que ninguém negociou**, escondido numa linha de item;
- **um total que não bate com a soma dos itens**;
- **lançamentos sem categoria** ("diversos", "outros", vazio), que somem das análises de gasto
  por categoria e atrapalham a negociação com fornecedores.

Conferir isso na mão, fatura por fatura, não escala. E colocar um LLM para ler todas as
faturas sai caro, é lento e não dá para auditar. Este projeto resolve **o máximo possível
com SQL, que é barato, explicável e reproduzível**, e chama a IA só para o que sobra.

## 2. Arquitetura

```mermaid
flowchart LR
    A[CSV / PDF de faturas] -->|POST /upload<br/>SHA-256 idempotente| B[(invoices<br/>invoice_items)]
    B -->|POST /audit| C[Regras SQL<br/>LAG / AVG OVER / SUM]
    C --> D[(audit_alerts)]
    B -->|POST /classify| E{Categoria ambígua?}
    E -- não --> F[Resolvida pelo SQL<br/>custo zero]
    E -- sim --> G{Histórico do<br/>fornecedor?}
    G -- sim --> F
    G -- não --> H[LLM<br/>JSON estrito + Pydantic]
    H -- timeout / erro / parse /<br/>confidence < 0.70 / sem key --> I[Fallback determinístico<br/>palavras-chave]
    H --> J[(invoice_classifications)]
    I --> J
    H & I --> K[(ai_usage_logs<br/>tokens, latência, fallback)]
    D & J & K -->|GET /export/excel| L[Excel para Compras]
    D & J & K -->|sql/views_powerbi.sql| M[Views + CSVs Power BI]
```

| Camada | Arquivo | Responsabilidade |
|---|---|---|
| Ingestão | `app/services/ingestion.py`, `app/parsers/` | CSV e PDF → modelo canônico; idempotência por SHA-256 por tenant |
| Regras SQL | `app/rules/sql_auditor.py` | 3 regras com window functions, gravadas em `audit_alerts` |
| IA com controle de custo | `app/ai/classifier.py` | seleção SQL → histórico do fornecedor → LLM → fallback; log de custo |
| Excel | `app/exporters/excel_report.py` | abas Resumo / Faturas / Alertas, formato BRL |
| Power BI | `sql/views_powerbi.sql`, `app/exporters/powerbi.py` | 3 views portáveis + exportação CSV |
| API | `app/main.py` | FastAPI, multi-tenant por `organization_id` |

Todas as tabelas têm `organization_id`, e todas as queries, views e relatórios filtram por tenant.

## 3. Trade-offs: por que SQL determinístico antes do LLM

| Critério | Regra SQL | LLM |
|---|---|---|
| Custo por fatura | ~0 | tokens de entrada e saída |
| Latência | ms, em lote | centenas de ms a segundos, por fatura |
| Reprodutibilidade | mesma entrada, mesmo alerta | não determinístico |
| Explicabilidade para auditoria | a query **é** a justificativa | precisa de validação e revisão |
| Bom em | aritmética, janelas de tempo, comparações históricas | texto livre, ambiguidade semântica |

Decisões tomadas a partir disso:

1. **Detecção de anomalias é 100% SQL.** Duplicidade, aumento de preço e divergência de total
   são problemas aritméticos. LLM aqui só traria custo e risco de alucinação.
2. **O LLM só vê faturas ambíguas.** A seleção é uma query (`category IS NULL OR LOWER(TRIM(category)) IN ('diversos', 'outros', ...)`).
   Faturas com categoria na origem nunca chegam ao modelo.
3. **Antes do LLM, mais uma etapa SQL.** Se o mesmo CNPJ tem exatamente uma categoria conhecida
   em outras faturas, ela é herdada sem custo (`sql_supplier_history`).
4. **Saída do LLM em contrato estrito.** `{category, confidence, executive_summary, needs_human_review}`,
   validada com Pydantic v2 (`strict=True`, `extra="forbid"`, categoria em taxonomia fechada).
   Qualquer desvio cai no fallback.
5. **O fallback é determinístico e sempre existe.** Ele entra quando não há API key, em timeout,
   erro da API, erro de parsing ou `confidence < 0.70`. O sistema funciona offline e sem custo, e
   a IA só melhora a cobertura. Sem retries automáticos (`max_retries=0`), para que custo e latência sejam previsíveis.
6. **Toda execução é medida.** `ai_usage_logs` guarda `organization_id`, `invoice_id`, `model`,
   `prompt_tokens`, `completion_tokens`, `latency_ms`, `used_fallback` e `fallback_reason`.
7. **Idempotência.** Reexecutar `/classify` não reclassifica nada nem gasta tokens de novo.
   Reexecutar `/audit` substitui os alertas SQL do tenant.

O que fica de fora nesta versão: o LLM não gera alertas nem altera valores, só categoriza e
resume. Casos com `needs_human_review=true` aparecem como "Revisão humana" no Excel.

## 4. Métricas reais do dataset de exemplo

Dataset sintético e determinístico (`seed=42`) com 59 faturas de 12 fornecedores, jan–set/2026:
50 no CSV, 3 em PDF e 6 sem categoria em `invoices_ambiguas.csv`.
Números gerados por `scripts/run_demo.py --sem-llm`:

| Indicador | Valor |
|---|---|
| Total faturado | **R$ 1.033.258,45** |
| Alertas gerados pelo SQL | **12** (4 duplicidades, 5 aumentos de preço, 3 divergências de total) |
| Economia potencial estimada | **R$ 97.870,39** (9,47% do gasto) |
| Faturas resolvidas por SQL (origem + histórico do fornecedor) | **54 de 59 (91,53%)** |
| Faturas que chegaram à camada de IA | 5 (8,47%) |
| % resolvido sem custo de IA (sem API key) | **100%**, 0 tokens |
| Faturas para revisão humana | 1 (descrição genérica: "Serviços diversos conforme contrato") |
| Latência média da camada de IA (fallback) | ~1–2 ms |
| Recall das regras sobre as anomalias plantadas | 12/12, sem falsos positivos |

Economia potencial por tipo:

| Tipo | Alertas | Economia potencial |
|---|---|---|
| Cobrança duplicada | 4 | R$ 76.266,98 |
| Aumento de preço (> 20% sobre a média histórica) | 5 | R$ 19.873,41 |
| Divergência de total | 3 | R$ 1.730,00 |

Com `ANTHROPIC_API_KEY` configurada, as mesmas 5 faturas vão ao LLM e o custo real fica
registrado em `ai_usage_logs` e na view `vw_eficiencia_ia`. As outras 54 continuam com custo zero.

## 5. Como rodar localmente (Windows / PowerShell)

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env                                  # opcional; padrão é SQLite local

.\.venv\Scripts\python.exe scripts\generate_sample_data.py    # dataset sintético
.\.venv\Scripts\python.exe -m pytest                          # testes
.\.venv\Scripts\python.exe scripts\run_demo.py --sem-llm      # pipeline completo + Excel + CSVs
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload   # API em http://127.0.0.1:8000/docs
```

`run_demo.py` cria um banco isolado (`data/demo/auditor_demo.db`), ingere o dataset, audita,
classifica e gera:

- `data/exports/auditoria_compras_demo.xlsx`
- `data/powerbi/vw_gasto_por_fornecedor.csv`, `vw_alertas_economia.csv`, `vw_eficiencia_ia.csv`

Para usar o LLM, defina `ANTHROPIC_API_KEY` no `.env` e rode sem `--sem-llm`. Modelo, timeout e
`max_tokens` são configuráveis (`AI_MODEL`, `AI_TIMEOUT_SECONDS`, `AI_MAX_TOKENS`).

## 6. Endpoints

| Método | Rota | Entrada | Saída |
|---|---|---|---|
| POST | `/upload` | multipart: `file` (.csv/.pdf) + `organization_id` | 201 novo / 200 `duplicate=true` (mesmo SHA-256 no tenant) |
| POST | `/audit` | `{"organization_id": "..."}` | alertas por tipo + economia potencial |
| POST | `/classify` | `{"organization_id": "..."}` | candidatas, resolvidas por SQL/LLM/fallback, tokens |
| GET | `/metrics` | `?organization_id=` | gasto, faturas, fornecedores, alertas por tipo/severidade |
| GET | `/alerts` | `?organization_id=&alert_type=&severity=&limit=&offset=` | alertas ordenados por economia potencial |
| GET | `/export/excel` | `?organization_id=` | arquivo `.xlsx` (Resumo, Faturas, Alertas) |

Exemplos (PowerShell, `curl.exe`):

```powershell
curl.exe -F "file=@data/sample/invoices.csv" -F "organization_id=demo" http://127.0.0.1:8000/upload
curl.exe -F "file=@data/sample/invoices_ambiguas.csv" -F "organization_id=demo" http://127.0.0.1:8000/upload
curl.exe -X POST -H "Content-Type: application/json" -d '{\"organization_id\":\"demo\"}' http://127.0.0.1:8000/audit
curl.exe -X POST -H "Content-Type: application/json" -d '{\"organization_id\":\"demo\"}' http://127.0.0.1:8000/classify
curl.exe "http://127.0.0.1:8000/alerts?organization_id=demo&severity=high"
curl.exe -o auditoria.xlsx "http://127.0.0.1:8000/export/excel?organization_id=demo"
```

Trecho de resposta do `/classify` sem API key:

```json
{
  "organization_id": "demo",
  "candidates": 6,
  "resolved_by_sql_history": 1,
  "resolved_by_llm": 0,
  "resolved_by_fallback": 5,
  "needs_human_review": 1,
  "llm_calls": 0,
  "prompt_tokens": 0,
  "completion_tokens": 0,
  "results": [
    {
      "invoice_number": "ALF-2026-0001",
      "category": "software",
      "confidence": 0.95,
      "resolution_source": "fallback_rules",
      "used_fallback": true,
      "fallback_reason": "no_api_key"
    }
  ]
}
```

## 7. Regras de auditoria (`app/rules/sql_auditor.py`)

| alert_type | SQL | Severidade |
|---|---|---|
| `duplicate_charge` | `LAG() OVER (PARTITION BY fornecedor, valor ORDER BY data)`, ≤ 7 dias | high ≥ R$ 5.000, senão medium |
| `price_increase` | `AVG() OVER (PARTITION BY fornecedor, item ... 1 PRECEDING)`, > 20%, histórico ≥ 2 | high ≥ 50%, medium ≥ 30%, senão low |
| `total_mismatch` | `SUM(invoice_items.line_total)` vs `invoices.total_amount`, tolerância R$ 0,01 | high ≥ R$ 1.000 ou ≥ 5%; low quando faturado abaixo |

## 8. Excel para Compras

`GET /export/excel` gera o arquivo em memória (openpyxl) com cabeçalho em negrito, largura
automática, filtro, cabeçalho congelado, valores em `R$ #.##0,00` e datas em `dd/mm/aaaa`:

- **Resumo**: total faturado, total de alertas, economia potencial estimada, % resolvido sem custo
  de IA, mais faturas, fornecedores, classificações por origem, tokens, latência e quebra por tipo de alerta.
- **Faturas**: número, fornecedor, CNPJ, data, categoria, origem da categoria, valor, alertas,
  economia potencial e status (`OK`, `Com alerta (n)`, `Revisão humana`, `Pendente de classificação`).
- **Alertas**: tipo, severidade, fornecedor, fatura, data, economia potencial e explicação,
  ordenados por severidade.

## 9. Power BI

`sql/views_powerbi.sql` tem 3 views escritas em SQL padrão, para SQLite e PostgreSQL:

| View | Grão | Uso no dashboard |
|---|---|---|
| `vw_gasto_por_fornecedor` | tenant × fornecedor | ranking de gasto, ticket médio, economia potencial por fornecedor |
| `vw_alertas_economia` | 1 linha por alerta | matriz tipo × severidade, top alertas, drill-down com explicação |
| `vw_eficiencia_ia` | tenant | % resolvido por SQL vs IA vs fallback, tokens, latência média, % fallback |

```powershell
# aplica as views no banco do DATABASE_URL e exporta os CSVs para data/powerbi/
.\.venv\Scripts\python.exe scripts\export_powerbi_csvs.py --organization-id demo
# formato padrão "br" (separador ; e decimal ,); use --formato us para , e .
```

No Power BI Desktop: **Obter dados → Texto/CSV**, selecione os 3 arquivos de `data/powerbi/`
(UTF-8 com BOM, para os acentos virem corretos). Para PostgreSQL, conecte direto nas views.

### Dashboard

<!-- Substitua pelo print do dashboard: salve como docs/dashboard-powerbi.png -->
![Dashboard Power BI](docs/dashboard-powerbi.png)

*Espaço reservado para o print do dashboard construído sobre as 3 views.*

## 10. Testes

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Os testes não fazem chamadas de rede (o LLM é um fake injetado e `ANTHROPIC_API_KEY` é removida
nos testes). Eles cobrem:

- ingestão idempotente, isolamento por tenant e validação de `organization_id`;
- as 3 regras SQL contra o gabarito de anomalias plantadas;
- IA: LLM só em faturas ambíguas, contrato JSON estrito, cada gatilho de fallback (sem key, timeout,
  erro de API, parsing, campo extra, categoria fora da taxonomia, confidence < 0.70), log de custo
  e idempotência;
- Excel: 3 abas, KPIs batendo com o banco, negrito, largura, formato BRL e endpoint;
- Power BI: criação idempotente das views, totais consistentes com as tabelas e CSVs pt-BR/US.

## 11. PostgreSQL

Defina `DATABASE_URL=postgresql+psycopg://...` e instale um driver (`psycopg[binary]`). No auditor,
a única diferença de dialeto é a diferença entre datas (`julianday()` no SQLite, subtração de `DATE`
no PostgreSQL). As views do Power BI usam só SQL padrão (`ROUND(CAST(... AS NUMERIC), 2)`,
`CASE`, `COALESCE`, `NULLIF`). A suíte de testes roda em SQLite.

## 12. Próximos passos

- Alembic para migrations (hoje o schema sai de `create_all`);
- custo em USD por modelo em `ai_usage_logs`, a partir de tabela de preços configurável;
- fila de revisão humana com aprovação e reaprendizado das palavras-chave;
- Row-Level Security no PostgreSQL por `organization_id`, para conectar o Power BI direto.
