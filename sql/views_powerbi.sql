-- =====================================================================================
-- Views para Power BI - Auditor de Compras IA
-- Portáveis entre SQLite (dev) e PostgreSQL (produção): só SQL padrão
-- (CTE, CASE, COALESCE, NULLIF, ROUND(CAST(... AS NUMERIC), n)), sem funções de data
-- específicas de dialeto. Todas expõem organization_id para filtro/RLS por tenant.
--
-- Aplicar: python scripts/export_powerbi_csvs.py  (recria as views e exporta os CSVs)
--
-- Categorias tratadas como "ambíguas" (mantenha em sincronia com
-- app/ai/classifier.py::AMBIGUOUS_CATEGORY_VALUES):
--   '', 'diversos', 'outros', 'geral', 'n/a', 'na', 'sem categoria', 'a classificar'
-- =====================================================================================

DROP VIEW IF EXISTS vw_gasto_por_fornecedor;
DROP VIEW IF EXISTS vw_alertas_economia;
DROP VIEW IF EXISTS vw_eficiencia_ia;

-- -------------------------------------------------------------------------------------
-- 1) Gasto por fornecedor: volume, ticket médio, alertas e economia potencial
-- -------------------------------------------------------------------------------------
CREATE VIEW vw_gasto_por_fornecedor AS
WITH faturas AS (
    SELECT
        i.organization_id,
        i.id AS invoice_id,
        i.supplier_tax_id,
        i.supplier_name,
        i.issue_date,
        i.total_amount,
        COALESCE(c.category, i.category) AS categoria
    FROM invoices i
    LEFT JOIN invoice_classifications c
           ON c.invoice_id = i.id
          AND c.organization_id = i.organization_id
),
alertas AS (
    SELECT
        a.organization_id,
        i.supplier_tax_id,
        COUNT(a.id)              AS qtd_alertas,
        SUM(a.potential_savings) AS economia_potencial
    FROM audit_alerts a
    JOIN invoices i
      ON i.id = a.invoice_id
     AND i.organization_id = a.organization_id
    GROUP BY a.organization_id, i.supplier_tax_id
)
SELECT
    f.organization_id,
    f.supplier_tax_id                                         AS cnpj_fornecedor,
    MAX(f.supplier_name)                                      AS fornecedor,
    MAX(f.categoria)                                          AS categoria,
    COUNT(f.invoice_id)                                       AS qtd_faturas,
    ROUND(CAST(SUM(f.total_amount) AS NUMERIC), 2)            AS total_faturado,
    ROUND(CAST(AVG(f.total_amount) AS NUMERIC), 2)            AS ticket_medio,
    MIN(f.issue_date)                                         AS primeira_fatura,
    MAX(f.issue_date)                                         AS ultima_fatura,
    COALESCE(MAX(al.qtd_alertas), 0)                          AS qtd_alertas,
    ROUND(CAST(COALESCE(MAX(al.economia_potencial), 0) AS NUMERIC), 2) AS economia_potencial,
    ROUND(CAST(100.0 * COALESCE(MAX(al.economia_potencial), 0)
               / NULLIF(SUM(f.total_amount), 0) AS NUMERIC), 2) AS pct_economia_sobre_gasto
FROM faturas f
LEFT JOIN alertas al
       ON al.organization_id = f.organization_id
      AND al.supplier_tax_id = f.supplier_tax_id
GROUP BY f.organization_id, f.supplier_tax_id;

-- -------------------------------------------------------------------------------------
-- 2) Alertas com economia potencial (1 linha por alerta, pronto para matriz/ranking)
-- -------------------------------------------------------------------------------------
CREATE VIEW vw_alertas_economia AS
SELECT
    a.organization_id,
    a.id                                             AS alert_id,
    a.alert_type                                     AS tipo_alerta,
    CASE a.alert_type
        WHEN 'duplicate_charge' THEN 'Cobrança duplicada'
        WHEN 'price_increase'   THEN 'Aumento de preço'
        WHEN 'total_mismatch'   THEN 'Divergência de total'
        ELSE a.alert_type
    END                                              AS tipo_alerta_descricao,
    a.severity                                       AS severidade,
    CASE a.severity WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END AS severidade_ordem,
    i.invoice_number                                 AS fatura,
    i.supplier_tax_id                                AS cnpj_fornecedor,
    i.supplier_name                                  AS fornecedor,
    COALESCE(c.category, i.category)                 AS categoria,
    i.issue_date                                     AS data_emissao,
    ROUND(CAST(i.total_amount AS NUMERIC), 2)        AS valor_fatura,
    ROUND(CAST(a.potential_savings AS NUMERIC), 2)   AS economia_potencial,
    a.resolution_source                              AS origem_resolucao,
    a.status,
    a.description                                    AS explicacao
FROM audit_alerts a
JOIN invoices i
  ON i.id = a.invoice_id
 AND i.organization_id = a.organization_id
LEFT JOIN invoice_classifications c
       ON c.invoice_id = i.id
      AND c.organization_id = i.organization_id;

-- -------------------------------------------------------------------------------------
-- 3) Eficiência da IA: % resolvido por SQL vs IA, fallback, tokens e latência média
--    resolucao: sql (categoria na origem ou histórico do fornecedor) | ia_llm |
--               fallback_regras | pendente
-- -------------------------------------------------------------------------------------
CREATE VIEW vw_eficiencia_ia AS
WITH resolucao AS (
    SELECT
        i.organization_id,
        i.id AS invoice_id,
        CASE
            WHEN c.resolution_source = 'ai_llm'               THEN 'ia_llm'
            WHEN c.resolution_source = 'fallback_rules'       THEN 'fallback_regras'
            WHEN c.resolution_source = 'sql_supplier_history' THEN 'sql'
            WHEN i.category IS NULL
              OR LOWER(TRIM(i.category)) IN ('', 'diversos', 'outros', 'geral', 'n/a', 'na',
                                             'sem categoria', 'a classificar') THEN 'pendente'
            ELSE 'sql'
        END AS resolucao,
        CASE WHEN c.needs_human_review THEN 1 ELSE 0 END AS revisao_humana
    FROM invoices i
    LEFT JOIN invoice_classifications c
           ON c.invoice_id = i.id
          AND c.organization_id = i.organization_id
),
por_org AS (
    SELECT
        organization_id,
        COUNT(*)                                                  AS total_faturas,
        SUM(CASE WHEN resolucao = 'sql'             THEN 1 ELSE 0 END) AS resolvidas_sql,
        SUM(CASE WHEN resolucao = 'ia_llm'          THEN 1 ELSE 0 END) AS resolvidas_ia_llm,
        SUM(CASE WHEN resolucao = 'fallback_regras' THEN 1 ELSE 0 END) AS resolvidas_fallback,
        SUM(CASE WHEN resolucao = 'pendente'        THEN 1 ELSE 0 END) AS pendentes,
        SUM(revisao_humana)                                       AS revisao_humana
    FROM resolucao
    GROUP BY organization_id
),
uso AS (
    SELECT
        organization_id,
        COUNT(*)                                                       AS execucoes_ia,
        SUM(CASE WHEN prompt_tokens + completion_tokens > 0 THEN 1 ELSE 0 END) AS chamadas_llm,
        SUM(CASE WHEN used_fallback THEN 1 ELSE 0 END)                 AS execucoes_com_fallback,
        SUM(prompt_tokens)                                             AS prompt_tokens,
        SUM(completion_tokens)                                         AS completion_tokens,
        AVG(latency_ms)                                                AS latencia_media_ms,
        AVG(CASE WHEN prompt_tokens + completion_tokens > 0 THEN latency_ms END) AS latencia_media_llm_ms
    FROM ai_usage_logs
    GROUP BY organization_id
)
SELECT
    p.organization_id,
    p.total_faturas,
    p.resolvidas_sql,
    p.resolvidas_ia_llm,
    p.resolvidas_fallback,
    p.pendentes,
    p.revisao_humana,
    ROUND(CAST(100.0 * p.resolvidas_sql      / NULLIF(p.total_faturas, 0) AS NUMERIC), 2) AS pct_resolvido_sql,
    ROUND(CAST(100.0 * p.resolvidas_ia_llm   / NULLIF(p.total_faturas, 0) AS NUMERIC), 2) AS pct_resolvido_ia_llm,
    ROUND(CAST(100.0 * p.resolvidas_fallback / NULLIF(p.total_faturas, 0) AS NUMERIC), 2) AS pct_resolvido_fallback,
    ROUND(CAST(100.0 * p.pendentes           / NULLIF(p.total_faturas, 0) AS NUMERIC), 2) AS pct_pendente,
    COALESCE(u.execucoes_ia, 0)            AS execucoes_ia,
    COALESCE(u.chamadas_llm, 0)            AS chamadas_llm,
    COALESCE(u.execucoes_com_fallback, 0)  AS execucoes_com_fallback,
    ROUND(CAST(100.0 * COALESCE(u.execucoes_com_fallback, 0)
               / NULLIF(u.execucoes_ia, 0) AS NUMERIC), 2)                    AS pct_fallback,
    COALESCE(u.prompt_tokens, 0)           AS prompt_tokens,
    COALESCE(u.completion_tokens, 0)       AS completion_tokens,
    ROUND(CAST(COALESCE(u.latencia_media_ms, 0) AS NUMERIC), 1)               AS latencia_media_ms,
    ROUND(CAST(COALESCE(u.latencia_media_llm_ms, 0) AS NUMERIC), 1)           AS latencia_media_llm_ms
FROM por_org p
LEFT JOIN uso u
       ON u.organization_id = p.organization_id;
