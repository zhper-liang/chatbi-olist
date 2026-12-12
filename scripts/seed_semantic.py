"""Idempotent semantic layer seeding script (SSOT Section 6.3 & 6.4).

Populates:
  1. app.value_index      : 74 categories (73 Olist + unknown), 27 Brazilian states,
                            8 order statuses, 6 payment types (115 total)
  2. app.semantic_docs    : 13 metrics from metrics.yaml + 8 business glossary terms (21 total)
  3. app.fewshot_examples : 18 high-quality `approved` examples (15 Metric DSL + 3 dw.* SQL)

All embeddings are computed via the live local GPU bge-m3 service (`EMBEDDING_URL`).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import sync_session_scope
from app.models import FewshotExample, SemanticDoc, ValueIndex
from app.semantic.compiler import compile_metric_query
from app.semantic.dsl import MetricQuery
from app.semantic.registry import DEFAULT_METRICS_PATH, MetricDef, get_metric_registry
from app.semantic.value_linker import embed_texts

REPO_ROOT = Path(__file__).resolve().parent.parent
CATEGORY_MAP_PATH = REPO_ROOT / "backend" / "app" / "semantic" / "category_map.json"

# Common Chinese synonyms to improve recall on natural-language business queries
CATEGORY_EXTRA_ALIASES: dict[str, list[str]] = {
    "家纺床品": ["床品", "床上用品", "床单", "被套", "家居纺织"],
    "健康美容": ["美妆", "个护", "美容护肤", "护肤品", "保健美容"],
    "电脑配件": ["计算机配件", "IT配件", "电脑外设", "数码配件"],
    "手表礼品": ["手表", "腕表", "礼品", "礼物"],
    "运动休闲": ["体育用品", "户外运动", "健身器材"],
    "家具装饰": ["家具", "家居装饰", "家装软装"],
    "手机通讯": ["手机", "通讯设备", "智能手机"],
    "家居日用": ["日用品", "生活用品", "家用品"],
    "汽车用品": ["汽配", "车载用品", "汽车配件"],
    "玩具": ["儿童玩具", "益智玩具"],
    "香水香氛": ["香水", "香氛"],
    "母婴用品": ["婴儿用品", "母婴", "宝宝用品"],
    "消费电子": ["电子产品", "3C数码", "数码产品"],
    "生活小家电": ["小家电", "小型家电"],
    "家用电器": ["家电", "电器"],
    "宠物用品": ["宠物", "猫粮狗粮"],
    "办公家具": ["办公桌椅", "电脑桌"],
    "文具办公": ["文具", "办公用品"],
    "时尚箱包配饰": ["箱包", "包包", "手袋"],
    "电竞电脑": ["游戏电脑", "组装游戏机"],
    "台式与笔记本电脑": ["电脑", "笔记本", "台式机"],
    "未知类目": ["未分类", "缺失类目", "空类目"],
}

BRAZIL_STATES: list[tuple[str, list[str]]] = [
    ("AC", ["AC", "Acre", "阿克里", "阿克里州", "Rio Branco", "里奥布兰科"]),
    ("AL", ["AL", "Alagoas", "阿拉戈斯", "阿拉戈斯州", "Maceió", "Maceio", "马塞约"]),
    ("AM", ["AM", "Amazonas", "亚马孙", "亚马逊", "亚马孙州", "Manaus", "马瑙斯"]),
    ("AP", ["AP", "Amapá", "Amapa", "阿马帕", "阿马帕州", "Macapá", "Macapa", "马卡帕"]),
    ("BA", ["BA", "Bahia", "巴伊亚", "巴伊亚州", "Salvador", "萨尔瓦多"]),
    ("CE", ["CE", "Ceará", "Ceara", "塞阿拉", "塞阿拉州", "Fortaleza", "福塔莱萨"]),
    ("DF", ["DF", "Distrito Federal", "联邦区", "巴西利亚", "Brasília", "Brasilia"]),
    ("ES", ["ES", "Espírito Santo", "Espirito Santo", "圣埃斯皮里图", "圣灵州", "Vitória", "Vitoria", "维多利亚"]),
    ("GO", ["GO", "Goiás", "Goias", "戈亚斯", "戈亚斯州", "Goiânia", "Goiania", "戈亚尼亚"]),
    ("MA", ["MA", "Maranhão", "Maranhao", "马拉尼昂", "马拉尼昂州", "São Luís", "Sao Luis", "圣路易斯"]),
    ("MG", ["MG", "Minas Gerais", "米纳斯吉拉斯", "米纳斯吉拉斯州", "米纳斯", "Belo Horizonte", "贝洛奥里藏特"]),
    ("MS", ["MS", "Mato Grosso do Sul", "南马托格罗索", "南马托格罗索州", "Campo Grande", "大坎普"]),
    ("MT", ["MT", "Mato Grosso", "马托格罗索", "马托格罗索州", "Cuiabá", "Cuiaba", "库亚巴"]),
    ("PA", ["PA", "Pará", "Para", "帕拉", "帕拉州", "Belém", "Belem", "贝伦"]),
    ("PB", ["PB", "Paraíba", "Paraiba", "帕拉伊巴", "帕拉伊巴州", "João Pessoa", "Joao Pessoa", "若昂佩索阿"]),
    ("PE", ["PE", "Pernambuco", "伯南布哥", "伯南布哥州", "Recife", "累西腓"]),
    ("PI", ["PI", "Piauí", "Piaui", "皮奥伊", "皮奥伊州", "Teresina", "特雷西纳"]),
    ("PR", ["PR", "Paraná", "Parana", "巴拉那", "巴拉那州", "Curitiba", "库里蒂巴"]),
    ("RJ", ["RJ", "Rio de Janeiro", "里约热内卢", "里约", "里约州", "Niterói", "Niteroi", "尼泰罗伊"]),
    ("RN", ["RN", "Rio Grande do Norte", "北里奥格兰德", "北里奥格兰德州", "Natal", "纳塔尔"]),
    ("RO", ["RO", "Rondônia", "Rondonia", "朗多尼亚", "朗多尼亚州", "Porto Velho", "韦柳港"]),
    ("RR", ["RR", "Roraima", "罗赖马", "罗赖马州", "Boa Vista", "博阿维斯塔"]),
    ("RS", ["RS", "Rio Grande do Sul", "南里奥格兰德", "南里奥格兰德州", "Porto Alegre", "阿雷格里港"]),
    ("SC", ["SC", "Santa Catarina", "圣卡塔琳娜", "圣卡塔琳娜州", "Florianópolis", "Florianopolis", "弗洛里亚诺波利斯"]),
    ("SE", ["SE", "Sergipe", "塞尔希培", "塞尔希培州", "Aracaju", "阿拉卡茹"]),
    ("SP", ["SP", "São Paulo", "Sao Paulo", "圣保罗", "圣保罗州", "Campinas", "坎皮纳斯", "Santos", "桑托斯"]),
    ("TO", ["TO", "Tocantins", "托坎廷斯", "托坎廷斯州", "Palmas", "帕尔马斯"]),
]

ORDER_STATUSES: list[tuple[str, list[str]]] = [
    ("delivered", ["delivered", "已送达", "已签收", "妥投", "已完成"]),
    ("shipped", ["shipped", "已发货", "运输中", "在途"]),
    ("canceled", ["canceled", "cancelled", "已取消", "取消订单", "撤单"]),
    ("unavailable", ["unavailable", "不可用", "缺货", "无效订单"]),
    ("invoiced", ["invoiced", "已开票", "已出票"]),
    ("processing", ["processing", "处理中", "备货中"]),
    ("created", ["created", "已创建", "新建订单"]),
    ("approved", ["approved", "已审核", "已批准"]),
]

PAYMENT_TYPES: list[tuple[str, list[str]]] = [
    ("credit_card", ["credit_card", "信用卡", "刷卡", "cartão de crédito"]),
    ("boleto", ["boleto", "银行付款单", "博莱托", "巴西银行单", "现金付款单"]),
    ("voucher", ["voucher", "代金券", "优惠券", "礼品券"]),
    ("debit_card", ["debit_card", "借记卡", "储蓄卡", "银行卡"]),
    ("not_defined", ["not_defined", "未定义支付"]),
    ("unknown", ["unknown", "未知支付方式"]),
]

BUSINESS_TERMS: list[tuple[str, str]] = [
    (
        "valid_order_caliber",
        "有效订单口径：统计 GMV、订单数、实付总额、下单独立用户数、复购率时，默认排除已取消和不可用订单，即 order_status NOT IN ('canceled','unavailable')。",
    ),
    (
        "gmv_vs_payment_total",
        "GMV 与实付总额区别：GMV（gmv）统计商品成交额 SUM(price) 不含运费，底层视图为 dw.order_item_detail；实付总额（payment_total）含运费，底层视图为 dw.order_detail。",
    ),
    (
        "unique_customer_definition",
        "独立用户口径红线：Olist 中 customer_id 按单生成不唯一，统计独立用户数（UV / 买家数）和复购率时必须使用 customer_unique_id。",
    ),
    (
        "sim_clock_time_rule",
        "当前时间与数据回放规则：数据库使用模拟时钟 dw.sim_now()（默认 2018-08-31 23:59:59），查询最近 N 天或相对日期时严禁使用 CURRENT_DATE 或 NOW()，必须基于 dw.sim_now()。",
    ),
    (
        "late_delivery_definition",
        "物流延期与履约时长口径：仅统计已送达订单（order_status = 'delivered'）；当 delivered_ts > estimated_ts 时 is_late 为 true；delivery_days 为下单到签收天数。",
    ),
    (
        "bad_review_definition",
        "差评与评论粒度口径：1~2 星（score <= 2）定义为差评；评论指标（bad_review_rate、avg_review_score）基于 dw.review_detail（每条评论 review_pk 一行，已预聚合主类目和主卖家防 fan-out）。",
    ),
    (
        "grain_alignment_rule",
        "视图粒度对齐原则：dw.order_item_detail（订单行粒度，支持品类/卖家维度）、dw.order_detail（订单粒度，支持支付方式/履约指标）、dw.review_detail（评论粒度）不可跨视图混查，跨粒度指标需拆分为多次 query_metric 调用。",
    ),
    (
        "brazil_currency_brl",
        "货币与区域说明：Olist 为巴西电商平台，所有金额单位均为巴西雷亚尔（BRL / R$）；州维度采用巴西两字母缩写（如 SP=圣保罗、RJ=里约热内卢、MG=米纳斯吉拉斯）。",
    ),
]


def _format_metric_doc(m: MetricDef) -> str:
    aliases = "、".join(m.aliases)
    dims = ", ".join(m.dimensions)
    filters = " AND ".join(m.default_filters) if m.default_filters else "无"
    formula = (
        m.expr
        if m.type == "standard"
        else (
            f"{m.numerator} / NULLIF({m.denominator}, 0)"
            if m.type == "ratio"
            else f"custom template {m.template}"
        )
    )
    return (
        f"指标 {m.name}（{m.label}），别名：{aliases}；"
        f"视图：{m.base}，类型：{m.type}，公式：{formula}；"
        f"默认过滤：{filters}；时间字段：{m.time_field}；支持维度：{dims}。"
    )


def _build_value_rows() -> tuple[list[dict[str, Any]], list[str]]:
    categories = json.loads(CATEGORY_MAP_PATH.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    embed_inputs: list[str] = []

    for cat in categories:
        cn = cat["category_cn"].strip()
        en = cat["category_en"].strip()
        pt = cat["category_pt"].strip()
        extra = CATEGORY_EXTRA_ALIASES.get(cn, [])
        aliases = list(dict.fromkeys([cn, en, pt, *extra]))
        rows.append(
            {
                "table_name": "dw.order_item_detail",
                "column_name": "category_cn",
                "value": cn,
                "aliases": aliases,
                "lang": "zh",
            }
        )
        embed_inputs.append(f"商品类目 category_cn={cn} 英文={en} 葡语={pt} 别名={' '.join(aliases)}")

    for abbr, aliases in BRAZIL_STATES:
        dedup_aliases = list(dict.fromkeys(aliases))
        rows.append(
            {
                "table_name": "dw.order_detail",
                "column_name": "customer_state",
                "value": abbr,
                "aliases": dedup_aliases,
                "lang": "pt",
            }
        )
        embed_inputs.append(f"巴西州 customer_state={abbr} 州名与城市={' '.join(dedup_aliases)}")

    for status_val, aliases in ORDER_STATUSES:
        dedup_aliases = list(dict.fromkeys(aliases))
        rows.append(
            {
                "table_name": "dw.order_detail",
                "column_name": "order_status",
                "value": status_val,
                "aliases": dedup_aliases,
                "lang": "en",
            }
        )
        embed_inputs.append(f"订单状态 order_status={status_val} 别名={' '.join(dedup_aliases)}")

    for pay_val, aliases in PAYMENT_TYPES:
        dedup_aliases = list(dict.fromkeys(aliases))
        rows.append(
            {
                "table_name": "dw.order_detail",
                "column_name": "primary_payment_type",
                "value": pay_val,
                "aliases": dedup_aliases,
                "lang": "en",
            }
        )
        embed_inputs.append(
            f"支付方式 primary_payment_type={pay_val} 别名={' '.join(dedup_aliases)}"
        )

    return rows, embed_inputs


def _build_fewshot_seeds() -> list[dict[str, Any]]:
    registry = get_metric_registry()

    dsl_specs: list[tuple[str, dict[str, Any]]] = [
        (
            "2018年1月至8月每月的GMV走势如何？",
            {
                "metrics": ["gmv"],
                "dimensions": [],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01", "grain": "month"},
                "order_by": [{"field": "time_bucket", "desc": False}],
                "limit": 100,
            },
        ),
        (
            "2018年7月圣保罗州各商品类目GMV和含商品订单数Top10及环比变化",
            {
                "metrics": ["gmv", "item_order_count"],
                "dimensions": ["category_cn"],
                "filters": [{"field": "customer_state", "op": "=", "value": "SP"}],
                "time": {
                    "start": "2018-07-01",
                    "end": "2018-08-01",
                    "grain": "month",
                    "compare": "mom",
                },
                "order_by": [{"field": "gmv", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "2018年7月全平台GMV和含商品订单数较6月环比增长了多少？",
            {
                "metrics": ["gmv", "item_order_count"],
                "dimensions": [],
                "filters": [],
                "time": {"start": "2018-07-01", "end": "2018-08-01", "compare": "mom"},
                "order_by": [],
                "limit": 10,
            },
        ),
        (
            "2018年7月各品类的GMV同比去年同期对比Top10",
            {
                "metrics": ["gmv"],
                "dimensions": ["category_cn"],
                "filters": [],
                "time": {"start": "2018-07-01", "end": "2018-08-01", "compare": "yoy"},
                "order_by": [{"field": "gmv_curr", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "2018年各商品类目的客单价（AOV）排名前10",
            {
                "metrics": ["avg_order_value"],
                "dimensions": ["category_cn"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "avg_order_value", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "按买家所在州统计2018年总运费和商品销量Top10",
            {
                "metrics": ["freight_total", "item_count"],
                "dimensions": ["customer_state"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "freight_total", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "2018年各支付方式的实付总额和订单数分布",
            {
                "metrics": ["payment_total", "order_count"],
                "dimensions": ["primary_payment_type"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "payment_total", "desc": True}],
                "limit": 20,
            },
        ),
        (
            "2018年1月到8月每月下单独立用户数（UV）趋势",
            {
                "metrics": ["active_customers"],
                "dimensions": [],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01", "grain": "month"},
                "order_by": [{"field": "time_bucket", "desc": False}],
                "limit": 20,
            },
        ),
        (
            "2018年各州物流延期率和平均履约时长排名",
            {
                "metrics": ["late_delivery_rate", "avg_delivery_days"],
                "dimensions": ["customer_state"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "late_delivery_rate", "desc": True}],
                "limit": 30,
            },
        ),
        (
            "2018年各州用户复购率排名Top10",
            {
                "metrics": ["repurchase_rate"],
                "dimensions": ["customer_state"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "repurchase_rate", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "2018年各商品类目的差评率和平均评分对比",
            {
                "metrics": ["bad_review_rate", "avg_review_score"],
                "dimensions": ["category_cn"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "bad_review_rate", "desc": True}],
                "limit": 15,
            },
        ),
        (
            "电脑配件类目2018年4月到8月的月度差评率环比变化",
            {
                "metrics": ["bad_review_rate"],
                "dimensions": [],
                "filters": [{"field": "category_cn", "op": "=", "value": "电脑配件"}],
                "time": {
                    "start": "2018-04-01",
                    "end": "2018-09-01",
                    "grain": "month",
                    "compare": "mom",
                },
                "order_by": [{"field": "time_bucket", "desc": False}],
                "limit": 20,
            },
        ),
        (
            "2018年前两季度GMV同比增长率对比",
            {
                "metrics": ["gmv"],
                "dimensions": [],
                "filters": [],
                "time": {
                    "start": "2018-01-01",
                    "end": "2018-07-01",
                    "grain": "quarter",
                    "compare": "yoy",
                },
                "order_by": [{"field": "time_bucket", "desc": False}],
                "limit": 10,
            },
        ),
        (
            "圣保罗州（SP）和里约热内卢州（RJ）2018年7月实付总额与订单数对比",
            {
                "metrics": ["payment_total", "order_count"],
                "dimensions": ["customer_state"],
                "filters": [{"field": "customer_state", "op": "in", "value": ["SP", "RJ"]}],
                "time": {"start": "2018-07-01", "end": "2018-08-01"},
                "order_by": [{"field": "payment_total", "desc": True}],
                "limit": 10,
            },
        ),
        (
            "2018年GMV最高的Top10卖家及其含商品订单数",
            {
                "metrics": ["gmv", "item_order_count"],
                "dimensions": ["seller_id"],
                "filters": [],
                "time": {"start": "2018-01-01", "end": "2018-09-01"},
                "order_by": [{"field": "gmv", "desc": True}],
                "limit": 10,
            },
        ),
    ]

    examples: list[dict[str, Any]] = []
    for question, dsl_dict in dsl_specs:
        parsed = MetricQuery.model_validate(dsl_dict)
        compiled_sql = compile_metric_query(parsed, registry=registry)
        examples.append(
            {
                "question": question,
                "dsl_json": parsed.model_dump(mode="json"),
                "sql": compiled_sql,
            }
        )

    # 3 SQL-channel examples for long-tail questions (all valid under dw.* SQL Guard & sim_now())
    sql_specs: list[tuple[str, str]] = [
        (
            "统计全量订单在各订单状态（含已取消和不可用）的订单数及占比",
            (
                "SELECT order_status, COUNT(DISTINCT order_id) AS order_cnt, "
                "ROUND(CAST(COUNT(DISTINCT order_id) AS NUMERIC) / "
                "NULLIF(SUM(COUNT(DISTINCT order_id)) OVER (), 0), 4) AS order_ratio "
                "FROM dw.order_detail "
                "GROUP BY order_status "
                "ORDER BY order_cnt DESC LIMIT 20"
            ),
        ),
        (
            "对比物流延期订单与准时送达订单的平均用户评分差异",
            (
                "SELECT is_late, COUNT(DISTINCT order_id) AS delivered_orders, "
                "ROUND(AVG(review_score), 3) AS avg_review_score, "
                "ROUND(AVG(delivery_days)::numeric, 2) AS avg_delivery_days "
                "FROM dw.order_detail "
                "WHERE order_status = 'delivered' AND review_score IS NOT NULL "
                "GROUP BY is_late "
                "ORDER BY is_late DESC LIMIT 10"
            ),
        ),
        (
            "最近30天（以模拟时钟为准）各州已送达订单数与物流延期率Top10",
            (
                "SELECT customer_state, COUNT(DISTINCT order_id) AS delivered_orders, "
                "ROUND(AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END), 4) AS late_delivery_rate "
                "FROM dw.order_detail "
                "WHERE order_status = 'delivered' "
                "AND purchase_ts >= dw.sim_now() - INTERVAL '30 days' "
                "AND purchase_ts <= dw.sim_now() "
                "GROUP BY customer_state "
                "ORDER BY delivered_orders DESC LIMIT 10"
            ),
        ),
    ]

    for question, sql_text in sql_specs:
        examples.append({"question": question, "dsl_json": None, "sql": sql_text})

    return examples


def seed_semantic() -> dict[str, int]:
    registry = get_metric_registry(reload=True)
    if len(registry.list_metrics()) < 13:
        raise RuntimeError(
            f"Expected at least 13 metrics in {DEFAULT_METRICS_PATH}, found {len(registry.list_metrics())}"
        )

    # 1. Prepare value_index rows & embed
    value_rows, value_texts = _build_value_rows()
    value_vecs = embed_texts(value_texts, timeout_s=60.0)
    if len(value_vecs) != len(value_rows):
        raise RuntimeError(
            f"Failed to embed app.value_index rows via bge-m3 "
            f"(expected {len(value_rows)}, got {len(value_vecs)})"
        )

    # 2. Prepare semantic_docs rows & embed
    doc_rows: list[dict[str, Any]] = []
    for metric in registry.list_metrics():
        doc_rows.append(
            {
                "kind": "metric",
                "name": metric.name,
                "content": _format_metric_doc(metric),
            }
        )
    for term_name, term_content in BUSINESS_TERMS:
        doc_rows.append(
            {
                "kind": "term",
                "name": term_name,
                "content": term_content,
            }
        )
    doc_vecs = embed_texts([d["content"] for d in doc_rows], timeout_s=60.0)
    if len(doc_vecs) != len(doc_rows):
        raise RuntimeError(
            f"Failed to embed app.semantic_docs rows via bge-m3 "
            f"(expected {len(doc_rows)}, got {len(doc_vecs)})"
        )

    # 3. Prepare 18 approved few-shot examples & embed
    fewshot_rows = _build_fewshot_seeds()
    fewshot_vecs = embed_texts([f["question"] for f in fewshot_rows], timeout_s=60.0)
    if len(fewshot_vecs) != len(fewshot_rows):
        raise RuntimeError(
            f"Failed to embed app.fewshot_examples rows via bge-m3 "
            f"(expected {len(fewshot_rows)}, got {len(fewshot_vecs)})"
        )

    # 4. Idempotent database writes inside one transaction
    with sync_session_scope() as session:
        for row, vec in zip(value_rows, value_vecs, strict=True):
            stmt = (
                pg_insert(ValueIndex)
                .values(**row, embedding=vec)
                .on_conflict_do_update(
                    constraint="uq_value_index_col_val",
                    set_={
                        "aliases": row["aliases"],
                        "lang": row["lang"],
                        "embedding": vec,
                    },
                )
            )
            session.execute(stmt)

        for doc, vec in zip(doc_rows, doc_vecs, strict=True):
            stmt = (
                pg_insert(SemanticDoc)
                .values(**doc, embedding=vec)
                .on_conflict_do_update(
                    constraint="uq_semantic_docs_kind_name",
                    set_={
                        "content": doc["content"],
                        "embedding": vec,
                    },
                )
            )
            session.execute(stmt)

        for fs, vec in zip(fewshot_rows, fewshot_vecs, strict=True):
            existing = session.execute(
                select(FewshotExample).where(FewshotExample.question == fs["question"])
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    FewshotExample(
                        question=fs["question"],
                        dsl_json=fs["dsl_json"],
                        sql=fs["sql"],
                        status="approved",
                        embedding=vec,
                    )
                )
            else:
                existing.dsl_json = fs["dsl_json"]
                existing.sql = fs["sql"]
                existing.status = "approved"
                existing.embedding = vec

    return {
        "value_index": len(value_rows),
        "semantic_docs": len(doc_rows),
        "fewshot_examples": len(fewshot_rows),
    }


def main() -> int:
    try:
        counts = seed_semantic()
    except Exception as exc:
        print(f"[FAIL] seed_semantic failed: {exc}", file=sys.stderr)
        return 1

    print(
        "[OK] Seeded semantic layer with GPU bge-m3 embeddings: "
        f"value_index={counts['value_index']}, "
        f"semantic_docs={counts['semantic_docs']}, "
        f"fewshot_examples={counts['fewshot_examples']} (all approved)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
