# ZenShop Meta Catalog plugin

Keeps the Facebook and Instagram product catalog in sync with [ZenShop](https://github.com/DigitalMori/ZenShop): prices, discounts, stock and images.

## Two ways to sync

- **Catalog Batch API:** changes are sent after product edits and orders. The whole catalog is queued again once a day. Failed calls are retried with increasing delays.
- **Scheduled feed:** a CSV that Commerce Manager downloads. Copy its address (it contains an access key) from the **Meta catalog** page of the backoffice.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Meta catalog ID | empty | From Commerce Manager, Catalog > Settings. |
| Catalog access token | empty | System user token with `catalog_management`. Stored encrypted. |
| Sync through the API | on | Off: only the scheduled feed is used. |
| Graph API version | `v24.0` |  |

## Catalog items

- One item per active variant of a listed product: id `<product id>-<variant id>`, `item_group_id` = product id. This matches the events of the [Meta Tracking plugin](https://github.com/DigitalMori/meta-tracking-plugin).
- Variants without an image or with a price of zero are skipped.
- The shop's public address must be correct: links and images are built from it.

## Backoffice

The **Meta catalog** page (permission `meta_catalog:manage`) shows queued products, errors and recent batches, and lets you resync everything or run a sync now.

## Install

Copy this repository to `app/plugins/meta_catalog` of a ZenShop checkout, then enable the plugin from the **Plugins** page and fill in its settings.

## Tests

The tests in `tests/` use ZenShop's fixtures: copy this repository to `app/plugins/meta_catalog` of a ZenShop checkout (a copy, not a symlink: the core refuses plugin folders outside `app/plugins`), then run from the ZenShop folder:

```bash
ENVIRONMENT=development python -m pytest -p tests.conftest <path to this repository>/tests
```

## License

GNU Affero General Public License v3.0 (see [LICENSE](LICENSE)), the same as ZenShop.
