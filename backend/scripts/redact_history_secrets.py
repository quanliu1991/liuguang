#!/usr/bin/env python
"""R5：清理历史消息/审计中残留的明文密码（一次性运维脚本）。

背景（PRD-v0.0.6 R5）：消息 98 等历史记录含明文 root 密码，永久存于
agent_messages.content 与 agent_audit_logs.summary。新代码已在入库前脱敏，
本脚本负责清洗存量。

用法（必须先备份！）：
    cd backend
    cp deploy_platform.db ../deploy_platform-backup-$(date +%Y%m%d%H%M%S).db
    venv/bin/python scripts/redact_history_secrets.py            # 预览（dry-run）
    venv/bin/python scripts/redact_history_secrets.py --apply    # 真正写库

规则与 redaction.redact_value 一致（键值对 + PEM + 特权用户名后裸强口令行），
只更新内容确实变化的行。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 让脚本在 backend/ 目录外也能跑（scripts/ 的父目录是 backend/）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.agent.redaction import redact_value  # noqa: E402

from database.models import AgentAuditLog, AgentMessage, SessionLocal  # noqa: E402


def _clean(db, query, field: str) -> tuple[int, int]:
    """返回 (扫描行数, 改写行数)。"""
    scanned = changed = 0
    for row in query.yield_per(200):
        scanned += 1
        original = getattr(row, field)
        if not isinstance(original, str) or not original:
            continue
        cleaned = redact_value(original)
        if cleaned != original:
            setattr(row, field, cleaned)
            changed += 1
    db.commit()
    return scanned, changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run 只预览）")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        msgs = db.query(AgentMessage).filter(AgentMessage.content.isnot(None))
        audits = db.query(AgentAuditLog).filter(AgentAuditLog.summary.isnot(None))

        if not args.apply:
            # dry-run：只在内存里比对，不 commit
            m_scanned = m_changed = a_scanned = a_changed = 0
            for row in msgs.yield_per(200):
                m_scanned += 1
                if isinstance(row.content, str) and redact_value(row.content) != row.content:
                    m_changed += 1
                    preview = row.content[:60].replace("\n", "\\n")
                    print(f"[dry-run] agent_messages#{row.id} 需清洗: {preview}...")
            for row in audits.yield_per(200):
                a_scanned += 1
                if isinstance(row.summary, str) and redact_value(row.summary) != row.summary:
                    a_changed += 1
                    print(f"[dry-run] agent_audit_logs#{row.id} 需清洗")
            print(f"\n预览：消息 {m_changed}/{m_scanned} 行、审计 {a_changed}/{a_scanned} 行需清洗")
            print("确认无误后加 --apply 执行（请确保已有数据库备份）")
            db.rollback()
            return 0

        m_scanned, m_changed = _clean(db, msgs, "content")
        a_scanned, a_changed = _clean(db, audits, "summary")
        print(f"完成：消息 {m_changed}/{m_scanned} 行、审计 {a_changed}/{a_scanned} 行已清洗")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
