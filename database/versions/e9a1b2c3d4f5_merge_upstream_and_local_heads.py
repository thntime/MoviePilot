"""
合并上游同步链与本地迁移链，仅建立合并点、不改动任何表结构。

上游 3.3 系列的 merge 迁移（c7e0a3f5b912）与本地合并点（f2b8d4a6c1e9）各自成为 head，
启动时的 alembic upgrade head 会因「存在多个 head」直接失败。这里只建立合并点。
"""

revision = "e9a1b2c3d4f5"
down_revision = ("c7e0a3f5b912", "f2b8d4a6c1e9")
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
