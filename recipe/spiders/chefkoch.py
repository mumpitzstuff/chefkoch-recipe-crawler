import re
import json
import random
from urllib.parse import urlencode, urlsplit
from scrapy.spiders import CrawlSpider, Rule, Request
from scrapy.linkextractors import LinkExtractor
from scrapy.utils.asyncio import sleep

from ..util import text, html, strip_hash_qs, load_existing_recipe_ids


SEARCH_RESULTS_PAGE_RE = re.compile(r'^/rs/s\d+(?:[a-z]\d+(?:,\d+)*)?/([^/]+)/Rezepte\.html$')
CATEGORY_DOWNLOAD_SLOT = 'chefkoch-category'
RECIPE_SUGGESTIONS_URL = 'https://api.chefkoch.de/v2/search/suggestions/recipes'


def normalize_markdown_href(value):
    match = re.fullmatch(r'\[[^\]]+\]\((https?://[^)\s]+)\)', value)
    return match.group(1) if match else value


def search_term_key(value):
    return re.sub(r'[^0-9a-zäöüß]+', '', value.casefold())


def recipe_search_words(url):
    match = re.fullmatch(r'/rezepte/\d+/([^/]+?)(?:\.html)?', urlsplit(url).path)
    if not match:
        return []
    words = re.split(r'[-_]+', match.group(1))
    return list(dict.fromkeys(word for word in words if word and word[0].isupper()))


def recipe_search_terms(url, ingredients, tags, author_name=None):
    terms = recipe_search_words(url)
    if isinstance(ingredients, list):
        for ingredient in ingredients:
            if not isinstance(ingredient, dict):
                continue
            name = ingredient.get('name')
            if isinstance(name, str):
                match = re.search(r'[^\W\d_]+', name)
                if match:
                    terms.append(match.group())
    if isinstance(tags, list):
        terms.extend(' '.join(tag.split()) for tag in tags if isinstance(tag, str) and tag.strip())
    if isinstance(author_name, str):
        author_name = ' '.join(author_name.split())
        if author_name:
            terms.append(author_name)
    return terms


def author_search_terms(author_name):
    if not isinstance(author_name, str):
        return []
    author_name = ' '.join(author_name.split())
    return [author_name] if author_name else []


class ChefkochSpider(CrawlSpider):
    name = 'chefkoch'
    allowed_domains = ['chefkoch.de']
    start_urls = ['https://www.chefkoch.de/rezepte/']

    rules = (
        # category pages — crawled slowly to avoid triggering rate limits
        Rule(
            LinkExtractor(
                allow=(r'/rs/s\d+(?:[a-z]\d+(?:,\d+)*)?/'),
                process_value=normalize_markdown_href
            ),
            process_request='process_category_request'
        ),
        # recipes
        Rule(
            LinkExtractor(
                allow=(r'www\.chefkoch\.de/rezepte/\d+'),
                # Clean up URLs parts for tracking, as this pollutes the cache and could give duplicates.
                # - hash is often included for tracking the session
                # - query string may be present for tracking plus recipe traffic source
                process_value=strip_hash_qs,
                # omit plus recipes, for which we have no access
                restrict_css='*:not([data-vars-payed-content-type=plus_recipe]) > a'
            ),
            callback='parse_recipe',
            process_request='process_recipe_request',
            follow=True
        )
    )

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        download_slots = crawler.settings.getdict('DOWNLOAD_SLOTS')
        download_slots[CATEGORY_DOWNLOAD_SLOT] = {
            **download_slots.get(CATEGORY_DOWNLOAD_SLOT, {}),
            'delay': crawler.settings.getfloat('CATEGORY_DOWNLOAD_DELAY', 30.0),
            'jitter': 0.0,
        }
        crawler.settings.set(
            'DOWNLOAD_SLOTS', download_slots, priority=crawler.settings.maxpriority()
        )
        spider.recipe_json_file = crawler.settings.get('RECIPE_JSON_FILE')
        spider.recipe_search_mode = crawler.settings.getbool('RECIPE_SEARCH_MODE', False)
        spider.author_search_mode = crawler.settings.getbool('AUTHOR_SEARCH_MODE', False)
        spider.recipe_search_suggestion_limit = crawler.settings.getint(
            'RECIPE_SEARCH_SUGGESTION_LIMIT', 20
        )
        spider.searched_search_terms = set()
        if (spider.recipe_search_mode or spider.author_search_mode) and not spider.recipe_json_file:
            mode = 'AUTHOR_SEARCH_MODE' if spider.author_search_mode else 'RECIPE_SEARCH_MODE'
            raise ValueError(f'{mode} requires RECIPE_JSON_FILE')
        if spider.recipe_search_mode and spider.author_search_mode:
            raise ValueError('RECIPE_SEARCH_MODE and AUTHOR_SEARCH_MODE cannot be combined')
        spider.update_only = crawler.settings.getbool('UPDATE_ONLY', False)
        if spider.update_only and not spider.recipe_json_file:
            raise ValueError('UPDATE_ONLY requires RECIPE_JSON_FILE')
        if (spider.recipe_search_mode or spider.author_search_mode) and spider.update_only:
            raise ValueError('UPDATE_ONLY cannot be combined with a search mode')
        spider.update_existing = (
            crawler.settings.getbool('UPDATE_EXISTING', False) or spider.update_only
        )
        if spider.update_existing and not spider.recipe_json_file:
            raise ValueError('UPDATE_EXISTING requires RECIPE_JSON_FILE')
        spider.deduplication_enabled = crawler.settings.getbool('DEDUPLICATION_ENABLED', True)
        if spider.deduplication_enabled and not spider.update_existing:
            existing_file = crawler.settings.get('EXISTING_RECIPES_FILE', 'recipes.jsonl')
            spider.existing_recipe_ids = load_existing_recipe_ids(existing_file)
            if spider.existing_recipe_ids:
                spider.logger.info('Loaded %d existing recipe IDs from %s - they will be skipped' % (len(spider.existing_recipe_ids), existing_file))
        else:
            spider.existing_recipe_ids = set()
            if spider.update_only:
                spider.logger.info('UPDATE_ONLY mode enabled: existing recipes from %s will be refreshed without link following.', spider.recipe_json_file)
            elif spider.update_existing:
                spider.logger.info('Existing recipes from %s will be refreshed.', spider.recipe_json_file)
            else:
                spider.logger.info('Deduplication is disabled via DEDUPLICATION_ENABLED=False.')
        return spider

    def process_category_request(self, request, response):
        """Apply a generous delay to category/search pages to avoid rate limiting."""
        if response.meta.get('recipe_search_mode') or response.meta.get('author_search_mode'):
            request_match = SEARCH_RESULTS_PAGE_RE.fullmatch(urlsplit(request.url).path)
            if not request_match:
                return None
            search_term = response.meta.get('search_term')
            if search_term:
                if (
                    search_term_key(request_match.group(1))
                    != search_term_key(search_term)
                ):
                    return None
            else:
                response_match = SEARCH_RESULTS_PAGE_RE.fullmatch(urlsplit(response.url).path)
                if not response_match:
                    return None
                if (
                    search_term_key(request_match.group(1))
                    != search_term_key(response_match.group(1))
                ):
                    return None
        return request.replace(
            meta={
                **request.meta,
                'download_slot': CATEGORY_DOWNLOAD_SLOT,
                **{
                    mode: True
                    for mode in ('recipe_search_mode', 'author_search_mode')
                    if response.meta.get(mode)
                },
            }
        )

    def process_recipe_request(self, request, response):
        match = re.search(r'/rezepte/(\d+)/', request.url)
        recipe_id = match.group(1) if match else None

        if (
            self.deduplication_enabled
            and not self.update_existing
            and recipe_id
            and recipe_id in self.existing_recipe_ids
        ):
            self.logger.debug(
                'Skipping already-known recipe %s (found on %s)', recipe_id, response.url
            )
            return None

        self.logger.debug(
            'Queuing recipe %s from %s', request.url, response.url
        )
        meta = {**request.meta}
        meta.pop('download_slot', None)
        if response.meta.get('recipe_search_mode') or response.meta.get('author_search_mode'):
            mode = 'author_search_mode' if response.meta.get('author_search_mode') else 'recipe_search_mode'
            meta[mode] = True
        if self.update_existing:
            meta['dont_cache'] = True
        return request.replace(
            priority=10,
            meta=meta,
            **({
                'callback': (
                    self.parse_author_search_recipe
                    if response.meta.get('author_search_mode')
                    else self.parse_search_recipe
                )
            } if response.meta.get('recipe_search_mode') or response.meta.get('author_search_mode') else {})
        )

    def start_searches(self, search_terms, author_search_mode=False, search_urls_by_term=None):
        distinct_terms = []
        for term in search_terms:
            key = term.casefold()
            if key not in self.searched_search_terms:
                self.searched_search_terms.add(key)
                distinct_terms.append(term)
        search_urls_by_term = search_urls_by_term or {}
        search_urls = []
        for term in distinct_terms:
            key = term.casefold()
            search_url = search_urls_by_term.get(key)
            if not search_url:
                search_url = 'https://www.chefkoch.de/suche?' + urlencode({
                    'wo': '2',
                    'suche': term,
                })
            search_urls.append(search_url)
        if not search_urls:
            return None
        self.logger.info(
            'Added %d new Chefkoch search terms',
            len(distinct_terms),
        )
        return Request(
            url=search_urls[0],
            callback=self.parse_search_page,
            cb_kwargs={
                'search_urls': search_urls,
                'next_search_index': 1,
                'search_term': distinct_terms[0],
            },
            priority=10,
            meta={
                'download_slot': CATEGORY_DOWNLOAD_SLOT,
                'dont_cache': self.update_existing,
                'search_term': distinct_terms[0],
                (
                    'author_search_mode'
                    if author_search_mode
                    else 'recipe_search_mode'
                ): True,
                'handle_httpstatus_all': True,
            },
        )

    def parse_recipe_suggestions(self, response, search_terms):
        suggestion_terms = []
        suggestion_urls_by_term = {}
        if 200 <= response.status < 300:
            try:
                payload = json.loads(response.body.decode('utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = {}
            suggestions = payload.get('suggestions', []) if isinstance(payload, dict) else []
            if not isinstance(suggestions, list):
                suggestions = []
            for suggestion in suggestions:
                if not isinstance(suggestion, dict):
                    continue
                label = suggestion.get('label')
                if isinstance(label, str):
                    label = ' '.join(label.split())
                    if label:
                        suggestion_terms.append(label)
                        link = suggestion.get('link')
                        if isinstance(link, str) and link.strip():
                            suggestion_urls_by_term[label.casefold()] = response.urljoin(link)
        else:
            self.logger.warning(
                'Recipe suggestions returned HTTP %d; continuing with seed terms',
                response.status,
            )

        distinct_terms = []
        seen_terms = set()
        for term in [*search_terms, *suggestion_terms]:
            term = ' '.join(term.split())
            key = term.casefold()
            if term and key not in seen_terms:
                seen_terms.add(key)
                distinct_terms.append(term)

        seed_term_keys = {term.casefold() for term in search_terms}
        added_suggestions = sum(
            term.casefold() not in seed_term_keys for term in distinct_terms
        )
        self.logger.info(
            'Found %d unique recipe search terms; added %d distinct autocomplete terms',
            len(distinct_terms),
            added_suggestions,
        )
        random.shuffle(distinct_terms)
        request = self.start_searches(
            distinct_terms,
            search_urls_by_term=suggestion_urls_by_term,
        )
        if request:
            yield request

    def request_recipe_suggestions(self, search_terms):
        query = urlencode({
            'term': search_terms[0],
            'limit': self.recipe_search_suggestion_limit,
            'format': 'extended',
            'highlightPreTag': '<strong>',
            'highlightPostTag': '</strong>',
        })
        return Request(
            url=f'{RECIPE_SUGGESTIONS_URL}?{query}',
            callback=self.parse_recipe_suggestions,
            cb_kwargs={'search_terms': search_terms},
            headers={'Accept': 'application/json'},
            priority=20,
            meta={
                'download_slot': CATEGORY_DOWNLOAD_SLOT,
                'dont_cache': self.update_existing,
                'handle_httpstatus_all': True,
            },
        )

    async def parse_search_page(self, response, search_urls, next_search_index, search_term=None):
        if 200 <= response.status < 300:
            async for result in self._parse(response):
                yield result

        if next_search_index >= len(search_urls):
            return

        delay = self.settings.getfloat('CATEGORY_DOWNLOAD_DELAY', 30.0)
        await sleep(delay)
        yield Request(
            url=search_urls[next_search_index],
            callback=self.parse_search_page,
            cb_kwargs={
                'search_urls': search_urls,
                'next_search_index': next_search_index + 1,
                'search_term': search_term,
            },
            priority=10,
            meta={
                'download_slot': CATEGORY_DOWNLOAD_SLOT,
                'dont_cache': self.update_existing,
                'search_term': search_term,
                (
                    'author_search_mode'
                    if response.meta.get('author_search_mode')
                    else 'recipe_search_mode'
                ): True,
                'handle_httpstatus_all': True,
            },
        )

    def _requests_to_follow(self, response):
        requests = [request for request in super()._requests_to_follow(response) if request is not None]
        random.shuffle(requests)
        yield from requests

    async def start(self):
        recipe_json_file = self.settings.get('RECIPE_JSON_FILE')
        if recipe_json_file:
            self.logger.info('Seeding recipe-link discovery from JSON Lines file %s', recipe_json_file)
            urls = set()
            search_words = {}
            with open(recipe_json_file, encoding='utf-8') as fh:
                for line in fh:
                    try:
                        recipe = json.loads(line)
                        url = recipe.get('url')
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if not isinstance(url, str):
                        continue
                    url = strip_hash_qs(url)
                    parsed_url = urlsplit(url)
                    if (
                        parsed_url.scheme in ('http', 'https')
                        and parsed_url.hostname
                        and (parsed_url.hostname == 'chefkoch.de' or parsed_url.hostname.endswith('.chefkoch.de'))
                        and re.match(r'^/rezepte/\d+(?:/|$)', parsed_url.path)
                    ):
                        urls.add(url)
                        if self.author_search_mode:
                            for term in author_search_terms(recipe.get('author_name')):
                                search_words.setdefault(term.casefold(), term)
                        elif self.recipe_search_mode:
                            for word in recipe_search_terms(
                                url,
                                recipe.get('ingredients'),
                                recipe.get('tags'),
                                recipe.get('author_name'),
                            ):
                                search_words.setdefault(word.casefold(), word)
            urls = list(urls)
            if self.recipe_search_mode or self.author_search_mode:
                search_words = list(search_words.values())
                if not search_words:
                    self.logger.warning(
                        'No usable %s found in %s',
                        'author names' if self.author_search_mode else 'recipe search terms',
                        recipe_json_file,
                    )
                    return
                self.logger.info(
                    'Searching Chefkoch for %d distinct %s from %s',
                    len(search_words),
                    'author names' if self.author_search_mode else 'recipe search terms',
                    recipe_json_file,
                )
                if self.recipe_search_mode and self.recipe_search_suggestion_limit > 0:
                    yield self.request_recipe_suggestions(search_words)
                else:
                    random.shuffle(search_words)
                    request = self.start_searches(
                        search_words,
                        author_search_mode=self.author_search_mode,
                    )
                    if request:
                        yield request
                return
            random.shuffle(urls)
            for url in urls:
                yield Request(
                    url=url,
                    callback=self.parse_seed_recipe,
                    priority=10,
                    meta={
                        'dont_cache': self.update_existing
                    }
                )
            return

        recipe_urls = self.settings.get('RECIPE_URLS')
        if recipe_urls is not None:
            self.logger.info('Seeding from file %s' % recipe_urls)
            urls = []
            with open(recipe_urls) as fh:
                for line in fh:
                    url = line.strip()
                    if self.deduplication_enabled:
                        match = re.search(r'/rezepte/(\d+)/', url)
                        if match and match.group(1) in self.existing_recipe_ids:
                            continue
                    urls.append(url)
            random.shuffle(urls)
            for url in urls:
                yield Request(url=url, callback=self.parse_recipe)
        else:
            async for request in super().start():
                yield request.replace(
                    meta={
                        **request.meta,
                        'download_slot': CATEGORY_DOWNLOAD_SLOT,
                    }
                )

    def parse_seed_recipe(self, response):
        yield self.parse_recipe(response)
        if not self.update_only:
            yield from self._requests_to_follow(response)

    def parse_search_recipe(self, response):
        recipe = self.parse_recipe(response)
        yield recipe
        request = self.start_searches(
            recipe_search_terms(
                recipe['url'],
                recipe['ingredients'],
                recipe['tags'],
                recipe['author_name'],
            )
        )
        if request:
            yield request

    def parse_author_search_recipe(self, response):
        recipe = self.parse_recipe(response)
        yield recipe
        request = self.start_searches(
            author_search_terms(recipe['author_name']),
            author_search_mode=True,
        )
        if request:
            yield request

    def parse_recipe(self, response):
        meta = {
            k: text(c.css('.recipe-meta-property-group__value').get())
            for c in response.css('.recipe-meta-property-group__cell')
            if (k := text(c.css('.recipe-meta-property-group__title').get())) is not None
        }

        rating_avg_m = re.search(r'[\d,.]+', text(response.css('.ds-rating__avg, .ds-rating-avg strong').get()) or '')
        rating_count_m = re.search(r'\d+', text(response.css('.ds-rating__votes, .ds-rating-count').get()) or '')
        comment_count_m = re.search(r'\d+', text(response.css('.comments-link__link, .rds-comment-ctn-btn').get()) or '')

        author_url = response.css('.recipe-meta-property__link::attr(href), .recipe-author .bi-profile::attr(href)').get()
        if author_url:
            author_url = response.urljoin(author_url)

        match = re.search(r'/rezepte/(\d+)/', response.url)
        recipe_id = match.group(1) if match else None
        image_urls = self.extract_images(response, recipe_id)
        image_url = image_urls[0] if image_urls else response.css('meta[property="og:image"]::attr(content)').get()

        ld = self.get_ld_json_recipe(response)
        abstract = self.extract_abstract(response, ld)
        fallback_desc = (
            text(response.css('meta[name="description"]::attr(content)').get())
            or text(response.css('.recipe-intro, .recipe-text').xpath('string(.)').get())
        )
        description = text(ld.get('description')) or fallback_desc

        return {
            'url': response.url,
            'url_fingerprint': self.crawler.request_fingerprinter.fingerprint(response.request).hex(),
            'name': text(response.css('h1::text').get()),
            'image_url': image_url,
            'image_urls': image_urls,
            'description': description or abstract,
            'abstract': abstract,
            'preparation_time': meta.get('Arbeitszeit') or text(response.css('.recipe-preptime::text').get()),
            'difficulty': meta.get('Schwierigkeit') or text(response.css('.recipe-difficulty::text').get()),
            'date': meta.get('Erstellt am') or text(response.css('.recipe-date::text').get()),
            'rating_avg': rating_avg_m.group(0) if rating_avg_m else None,
            'rating_count': rating_count_m.group(0) if rating_count_m else None,
            'comment_count': comment_count_m.group(0) if comment_count_m else None,
            'author_name': meta.get('Rezeptautor:in') or text(response.css('.recipe-author .bi-profile::attr(data-vars-bi-username)').get()),
            'author_url': author_url,
            'portions': response.css('.ds-quantity-control input[name=quantity]::attr(value), .ds-quantity-control__amount::text, .recipe-servings input[name=portionen]::attr(value)').get(),
            'ingredients': self.extract_ingredients(response),
            'preparation': self.extract_preparation(response),
            'durations': self.extract_durations(response),
            'tags': self.extract_tags(response),
            'nutrition': self.extract_nutrition(response, ld),
        }

    def get_ld_json_recipe(self, response):
        """Extract the Schema.org Recipe object from application/ld+json."""
        for script in response.xpath('//script[contains(@type, "ld+json")]'):
            s = script.xpath('string()').get()
            if not s:
                continue
            try:
                data = json.loads(s.strip())
                if isinstance(data, list):
                    items = data
                elif isinstance(data, dict):
                    items = data.get('@graph', [data])
                else:
                    items = []
                for item in items:
                    if isinstance(item, dict):
                        t = item.get('@type')
                        if t == 'Recipe' or (isinstance(t, list) and 'Recipe' in t):
                            return item
            except Exception:
                pass
        return {}

    def extract_images(self, response, recipe_id=None):
        """Extract up to 10 recipe images from the HTML DOM."""
        if not recipe_id:
            match = re.search(r'/rezepte/(\d+)/', response.url)
            recipe_id = match.group(1) if match else None

        image_urls = []
        seen_keys = set()

        # Extract images from DOM slider / carousel
        for img in response.css(
            '.ds-slider-image img, .recipe-images img, .gallery-photos img, .recipe-image-carousel img'
        ):
            url = None
            srcset = img.attrib.get('srcset')
            if srcset:
                parts = [p.strip() for p in srcset.split(',') if p.strip()]
                if parts:
                    url = parts[-1].split()[0]
            if not url:
                url = img.attrib.get('src')

            if not url:
                continue

            url = response.urljoin(url)

            # Ensure image belongs to this recipe and ignore recommendations / teasers
            if recipe_id and f'/rezepte/{recipe_id}/' not in url:
                continue

            # Deduplicate by image ID or URL (e.g. infinite loop slides)
            match = re.search(r'/bilder/(\d+)/', url)
            key = match.group(1) if match else url
            if key in seen_keys:
                continue
            seen_keys.add(key)

            image_urls.append(url)
            if len(image_urls) >= 10:
                break

        # Fallback to og:image if no images were found in the DOM slider
        if not image_urls:
            og_image = response.css('meta[property="og:image"]::attr(content)').get()
            if og_image:
                image_urls.append(og_image)

        return image_urls[:10]

    def extract_abstract(self, response, ld):
        abstract = text(ld.get('abstract'))
        if abstract and abstract.lower() != 'null':
            return abstract

        for selector in (
            '.editorial-intro__text', '.recipe-intro', '.ds-recipe-intro'
        ):
            for node in response.css(selector):
                value = text(node.xpath('string(.)').get())
                if value and value.lower() not in {
                    'null', 'deine plus inhalte', 'meine plus inhalte'
                }:
                    return value

        return None

    def extract_ingredients(self, response):
        ingredients = []
        section = None
        for row in response.css('.ds-ingredients-table tr, .ingredients tr'):
            if row.css('th'):
                s = text(row.css('th').get())
                if s: s = s.strip(':')
                if s != '':
                    section = s
                continue
            if not row.css('td'):
                continue

            name = text(row.css('.ds-ingredients-table__ingredient-name').get())
            props = text(row.css('.ds-ingredients-table__ingredient-properties').get())

            if row.css('[data-testid="sponsored-ingredient-link"]'):
                props = None
                url = None
            else:
                url = row.css('td:last-child a::attr(href)').get()
                if url:
                    url = response.urljoin(url)

            if name:
                if props:
                    if props.startswith('(') and props.endswith(')'):
                        name = f"{name} {props}"
                    else:
                        name = f"{name} ({props})"
            else:
                name = text(row.css('td:last-child').get())

            # Amount is in .ds-ingredients-table__td--first (or first non-image td)
            amount = text(row.css('.ds-ingredients-table__td--first').get())
            if not amount:
                non_img_tds = [td for td in row.css('td') if 'image' not in (td.attrib.get('class') or '')]
                if len(non_img_tds) > 1:
                    amount = text(non_img_tds[0].get())

            ingredients.append({
                'section': section,
                'amount': amount,
                'name': name,
                'url': url
            })
        return ingredients

    def extract_preparation(self, response):
        steps = response.css('[data-testid="recipe-instruction"]::text, .instruction__text::text').getall()
        if not steps:
            steps = response.css('h2:contains("Zubereitung") + .ds-recipe-meta + .ds-box *::text').getall()
        return [s.strip() for s in steps if s.strip()]

    def extract_durations(self, response):
        durations = {}
        for cell in response.css('.ds-preparation-times__cell'):
            title = text(cell.css('.ds-preparation-times__title').get())
            val = text(cell.css('.ds-preparation-times__time').get())
            if title and val:
                durations[title] = val
        if not durations:
            for line in response.css('.ds-box > .ds-recipe-meta > *::text').getall():
                parts = line.strip().split(' ', 1)
                if len(parts) == 2:
                    durations[parts[0]] = parts[1]
        return durations

    def extract_tags(self, response):
        tags = response.css('.ds-filter-chip .ds-filter-chip__label::text, .recipe-tags .ds-tag::text').getall()
        return [text(s) for s in tags if text(s)]

    def extract_nutrition(self, response, ld):
        nutrition = self.extract_nuxt_nutrition(response)
        ld_nutrition = ld.get('nutrition') if isinstance(ld, dict) else None
        if isinstance(ld_nutrition, dict):
            ld_nutrition = [ld_nutrition]

        for values in ld_nutrition if isinstance(ld_nutrition, list) else []:
            if not isinstance(values, dict):
                continue
            basis = str(values.get('servingSize', '')).lower()
            label = 'pro 100 g' if '100' in basis else 'pro Portion'
            if label not in nutrition:
                nutrition[label] = {
                    key: str(value).strip()
                    for key, value in values.items()
                    if key not in {'@type', 'servingSize'} and value is not None
                }

        if not nutrition:
            label = text(response.css('.ds-tab-nav__link--active::text').get()) or 'Pro Portion'
            values = self.extract_nutrition_cells(response)
            if values:
                nutrition['pro 100 g' if '100' in label else 'pro Portion'] = values
        return nutrition

    def extract_nuxt_nutrition(self, response):
        script = response.css('#__NUXT_DATA__::text').get()
        if not script:
            return {}
        try:
            state = json.loads(script)
        except json.JSONDecodeError:
            return {}

        record = next((
            value for value in state
            if isinstance(value, dict) and 'per100g' in value
        ), None)
        if not record:
            return {}

        def decode(value):
            if isinstance(value, int) and 0 <= value < len(state):
                return decode_node(state[value])
            return value

        def decode_node(value):
            if isinstance(value, dict):
                return {key: decode(item) for key, item in value.items()}
            if isinstance(value, list):
                return [decode(item) for item in value]
            return value

        metadata = {
            'per100g', 'source', 'status', 'servingBasis',
            'servingCount', 'missingIngredientIds',
        }
        values = decode_node(record)
        portion = {
            key: str(value).strip()
            for key, value in values.items()
            if key not in metadata and value is not None
        }
        per_100g = values.get('per100g')
        nutrition = {'pro Portion': portion} if portion else {}
        if isinstance(per_100g, dict):
            nutrition['pro 100 g'] = {
                key: str(value).strip()
                for key, value in per_100g.items()
                if value is not None
            }
        return nutrition

    def extract_nutrition_cells(self, container):
        cells = {}
        for cell in container.css('.ds-nutrition__cell, .nutrition-card__partial, tr'):
            name = text(cell.css(
                '.ds-nutrition__title::text, .nutrition-card__title::text, th::text, td:first-child::text'
            ).get())
            value = text(cell.css(
                '.ds-nutrition__value::text, .nutrition-card__basis::text, td:last-child::text'
            ).get())
            if name and value:
                cells[name.rstrip(':')] = value
        return cells
