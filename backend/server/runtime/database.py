from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from server.api.runtime.database import *  # noqa: F403
else:
    from server.runtime import _alias

    _alias(__name__)
