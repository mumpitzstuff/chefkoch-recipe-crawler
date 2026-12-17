
import logging


logging.getLogger('charset_normalizer').setLevel(logging.WARNING)

BOT_NAME = "recipe"
SPIDER_MODULES = ["recipe.spiders"]
LOG_FORMATTER = "recipe.logformatter.RecipeLogFormatter"

# Scrapy's optional callback-source AST check can fail on inspected source.
WARN_ON_GENERATOR_RETURN_VALUE = False

# Pagination links only appear during browsing through the pages, needs depth.
DEPTH_LIMIT = 500

# Recipe pages use the default domain slot; category/search pages use a named slot.
DOWNLOAD_DELAY = 0.6
CATEGORY_DOWNLOAD_DELAY = 10.0
# Keep both slot delays exact.
DOWNLOAD_DELAY_JITTER = 0

# Mimic a real browser to avoid bot detection.
# The server blocks requests based on headers, not IP (same IP works in a browser).
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/130.0.0.0 Safari/537.36'
)

# Send browser-like headers with every request.
DEFAULT_REQUEST_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7',
    'Accept-Encoding': 'gzip, deflate, br',
    'Upgrade-Insecure-Requests': '1',
}

# Enable cookies — sites use session cookies as part of bot detection.
COOKIES_ENABLED = True
# Useful for development, and we want to keep the raw sources too.
HTTPCACHE_ENABLED = False
# Speedup when crawling from cache (at the expense of memory use)
CONCURRENT_ITEMS = 1500
REACTOR_THREADPOOL_MAXSIZE = 50

# Deduplication of recipes (skips already scraped recipes from recipes.jsonl and drops duplicates)
DEDUPLICATION_ENABLED = True
RECIPE_SEARCH_MODE = False
AUTHOR_SEARCH_MODE = False
RECIPE_SEARCH_SUGGESTION_LIMIT = 20

# Re-fetch recipes in RECIPE_JSON_FILE and include refreshed plus newly discovered items.
UPDATE_EXISTING = False
# Re-fetch recipes in RECIPE_JSON_FILE only, without discovering new recipes or following links.
UPDATE_ONLY = False

RETRY_TIMES = 50
RETRY_HTTP_CODES = [429]

DOWNLOADER_MIDDLEWARES = {
    'scrapy.downloadermiddlewares.retry.RetryMiddleware': None,
    'recipe.requestretry.TooManyRequestsRetryMiddleware': 500,
}

ITEM_PIPELINES = {
    'recipe.pipelines.DuplicatesPipeline': 300,
}
