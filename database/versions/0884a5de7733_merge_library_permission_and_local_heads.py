"""
合并上游媒体库权限迁移与本地合并点，仅建立合并点、不改动任何表结构。

上游同步后新增的迁移链（e38ac4b624d1，基于 d13c4e7b82af）与本地合并点
（a7e3c9d1b5f2）各自成为 head，启动时的 alembic upgrade head 会因存在多个 head 失败。
"""

revision = "0884a5de7733"
down_revision = ("a7e3c9d1b5f2", "e38ac4b624d1")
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
