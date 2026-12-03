"""
合并两条迁移链：播出搜索重试（c3f8a1d6e2b4）与上游 3.2.19 音乐艺人别名链（c3e8b5a1d942）。

两条链都接在 c4e8f1a29b03 之后，各自独立演进。合并上游后如果任其保持两个 head，
启动时的 `alembic upgrade head` 会因「存在多个 head」直接失败。这里只建立合并点、
不改动任何表结构：已升级到 c3f8a1d6e2b4 的实例会先补跑 c3e8b5a1d942 分支，再落到本合并点。
"""

revision = "f2b8d4a6c1e9"
down_revision = ("c3f8a1d6e2b4", "c3e8b5a1d942")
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
