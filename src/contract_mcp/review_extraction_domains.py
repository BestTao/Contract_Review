from __future__ import annotations


REVIEW_EXTRACTION_DOMAINS = [
    {
        "domain": "basic_info",
        "domain_name": "基础信息",
        "coverage": "合同名称、编号、主体、标的、签订时间、有效期、附件、交期、验收、付款等。",
    },
    {
        "domain": "party_consistency",
        "domain_name": "主体一致性",
        "coverage": "抬头、正文、签署页、盖章、授权链。",
    },
    {
        "domain": "payment_acceptance",
        "domain_name": "付款与验收",
        "coverage": "付款节点、付款前提、背靠背、验收、视为验收、质保金或保函。",
    },
    {
        "domain": "delivery_warranty",
        "domain_name": "交付与质保",
        "coverage": "交货期、起算点、货物数量、质保期、质保起算。",
    },
    {
        "domain": "liability_termination",
        "domain_name": "违约责任与解除",
        "coverage": "违约金比例、责任上限、倍数处罚、IP 赔偿、质量违约、解除权。",
    },
    {
        "domain": "fees_dispute",
        "domain_name": "费用与争议解决",
        "coverage": "卸货费、安装费、培训费、争议解决、管辖。",
    },
]

REVIEW_EXTRACTION_DOMAIN_IDS = frozenset(
    item["domain"] for item in REVIEW_EXTRACTION_DOMAINS
)
