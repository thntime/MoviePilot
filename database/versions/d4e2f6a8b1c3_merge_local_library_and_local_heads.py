"""
合并上游本地媒体库浏览迁移与本地既有合并点，仅建立合并点、不改动任何表结构。

上游同步后新增的迁移链（ce41af6d802b，基于 9b7c4d2e1f60）与本地合并点（c9d3e5f7a1b2）
各自成为 head，启动时的 alembic upgrade head 会因存在多个 head 失败。
"""

revision = "d4e2f6a8b1c3"
down_revision = ("c9d3e5f7a1b2", "ce41af6d802b")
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
