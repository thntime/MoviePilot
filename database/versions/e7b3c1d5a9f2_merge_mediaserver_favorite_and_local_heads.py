"""
合并上游媒体服务器收藏迁移与本地合并点，仅建立合并点、不改动任何表结构。

上游同步后新增的迁移链（a4c9e2f1b8d3）与本地既有合并点（b2e7d4a9c6f1）
各自成为 head，启动时的 alembic upgrade head 会因存在多个 head 失败。
"""

revision = "e7b3c1d5a9f2"
down_revision = ("b2e7d4a9c6f1", "a4c9e2f1b8d3")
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
