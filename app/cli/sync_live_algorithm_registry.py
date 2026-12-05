"""Create the synthetic live-only catalog entry when explicitly invoked."""

from app.application.live.algorithms import sync_fixture_metadata
from app.core.config import get_settings
from app.db.session import create_session_factory


def main() -> None:
    factory = create_session_factory(get_settings())
    with factory.begin() as session:
        metadata = sync_fixture_metadata(session)
        print(f"Live fixture metadata synchronized: {metadata.key}")


if __name__ == "__main__":
    main()
