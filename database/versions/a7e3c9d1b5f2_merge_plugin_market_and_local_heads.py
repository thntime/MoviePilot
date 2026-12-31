"""
合并上游插件市场快照迁移与本地合并点，仅建立合并点、不改动任何表结构。

上游同步后新增的迁移链（d13c4e7b82af，基于 18ef53be214c）与本地合并点
（d4e2f6a8b1c3）各自成为 head，启动时的 alembic upgrade head 会因存在多个 head 失败。
"""

revision = "a7e3c9d1b5f2"
down_revision = ("d4e2f6a8b1c3", "d13c4e7b82af")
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
