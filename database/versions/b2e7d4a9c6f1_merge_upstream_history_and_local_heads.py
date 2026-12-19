"""
合并上游整理历史、订阅清理迁移与本地合并点，仅建立合并点、不改动任何表结构。

上游同步后新增的迁移链（f3a7c1d9e2b4）与本地既有合并点（e9a1b2c3d4f5）
各自成为 head，启动时的 alembic upgrade head 会因存在多个 head 失败。
"""

revision = "b2e7d4a9c6f1"
down_revision = ("e9a1b2c3d4f5", "f3a7c1d9e2b4")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    仅合并两条迁移分支，不改动表结构。
    """


def downgrade() -> None:
    """
    合并点没有可回滚的结构变化。
    """
