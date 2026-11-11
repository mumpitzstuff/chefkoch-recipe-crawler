# Spider for recipes from chefkoch.de

A spider to crawl recipe data from [chefkoch.de](https://www.chefkoch.de).

Note that PLUS recipes, for which an account is needed, are not included.

## Setup

Requires: [Python 3](https://www.python.org/) (tested with Python 3.12.3).

```
pip install -r requirements.txt
```

## Develop

You can look at the output of a single recipe with the help of `scrapy parse`:

```
scrapy parse -c parse_recipe https://www.chefkoch.de/rezepte/4291431709202820/Spargel-Walnuss-Pesto.html
```

To view what pages would be traversed, you can use the `_parse` callback
(though this could change when [CrawlSpider](https://docs.scrapy.org/en/latest/topics/spiders.html#crawlspider)
internals are changed):

```
scrapy parse -c _parse https://www.chefkoch.de/rezepte/
```


## Run

```
scrapy crawl chefkoch -o recipes.jsonl 2>&1 | \
  grep --line-buffered -v "^{'url'" | \
  tee recipes.log
```

Note that this will take a bit more than a week to run.
Data is saved in the [JSON Lines](https://jsonlines.org/) file `recipes.jsonl`, and the logs
are saved to `recipes.log` (relevant for checking errors).

All requests and responses are cached in `.scrapy/httpcache/`. If you want to work on fresh
data, which is then fetched all anew from the website again, remove that directory.

### Getting specific recipes

There is a long collection of categories to traverse. We are only interested in the recipes
themselves. To get all discovered recipes, one can set the `RECIPE_URLS` setting to a file
containing recipe URLs to crawl, e.g.:


```sh
cat recipes.jsonl | jq -r '.url' >urls
cat recipes.log | sed 's/ $//;s/^.*Ignoring link (depth > [0-9]\+): //p;d' | grep '/rezepte/' >>urls
cat urls | sort | uniq >urls.uniq
scrapy crawl chefkoch -s RECIPE_URLS=urls.uniq -s DEPTH_LIMIT=0 # ...
```

Alternatively, to discover more recipes starting from an existing JSON Lines output file,
seed the spider from that file. The spider visits those recipe URLs in random
order and follows recipe and category links found on each page. Category pages use the
configured `CATEGORY_DOWNLOAD_DELAY` (30 seconds by default). Already-saved recipes are
not written again:

```sh
scrapy crawl chefkoch -s RECIPE_JSON_FILE=recipes.jsonl -O discovered.jsonl
```

To discover recipes through Chefkoch search instead, enable `RECIPE_SEARCH_MODE`.
The spider submits a separate search for each distinct slug word that starts with
an uppercase letter and the first alphabetic word from each ingredient name across
all recipes in the input file, in random order. Before searching, it requests up to
`RECIPE_SEARCH_SUGGESTION_LIMIT` autocomplete suggestions (20 by default) for the
first seed term and adds their labels as search terms. The suggestion endpoint
currently returns the same popular-search labels for different terms, so suggestions
may not be relevant to the seed. Search requests are spaced by
`CATEGORY_DOWNLOAD_DELAY` (30 seconds by default). It follows recipe links from each
search result page without following unrelated category pages. Search result
pagination pages for the same term are followed with the same delay:

```sh
scrapy crawl chefkoch -s RECIPE_JSON_FILE=recipes.jsonl -s RECIPE_SEARCH_MODE=True -O search-discovered.jsonl
```

To refresh the existing recipes as well as add newly discovered ones, enable
`UPDATE_EXISTING`. This bypasses existing-ID filtering and the HTTP cache. Keep the
input and output files separate so the seed data is not overwritten while it is being
read:

```sh
scrapy crawl chefkoch -s RECIPE_JSON_FILE=recipes.jsonl -s UPDATE_EXISTING=True -O recipes-updated.jsonl
```

The output contains the refreshed seed recipes and new discoveries, with duplicate IDs
within the run removed. Check the crawl log for failed requests before replacing the
original file; failed recipes will not appear in the output.

To combine the original file with the crawl output, keeping refreshed records when IDs
are present in both files, run:

```sh
python merge.py recipes.jsonl recipes-updated.jsonl -o recipes-merged.jsonl
```

Input files are read in order, so the last file takes precedence for duplicate recipe
IDs. The output must be a separate file from the inputs.


## Transform

To obtain data in CSV format instead of JSON Lines, the processing script can be ran:

```
python process.py -s -n recipes.jsonl
```

This results three CSV files `recipes.csv`, `recipes-ingredients.csv` and `recipes-preparation.csv`.

The `-s` option enables the transformation of ingredient amounts into value and unit.
To get an idea of all occuring amounts, the following command can be useful:

```
cat recipes.jsonl | jq -r -s '.[].ingredients[].amount' | sort | uniq -c | sort -nr
```

### Lookup source HTML

If you want to lookup the source HTML for a specific recipe, take its `url_fingerprint`
and locate its file in `.scrapy/httpcache/chefkoch` like this:

```bash
# assumes the bash shell
fingerprint=0123456789abcdef0123456789abcdef01234567
cat .scrapy/httpcache/chefkoch/${fp:0:2}/${fp}/response_body | gunzip
```


## Notes

* On the [all recipes page](https://www.chefkoch.de/rs/s0/Rezepte.html) you can find a total number of recipes.
* As this spider omits the PLUS recipes, the collected number will be lower.
* The number of pages per search filter is limited, so we cannot just crawl the unfiltered index.


## License

This software is distributed under the [MIT license](LICENSE).
Note that this applies to the software only, not to the data gathered from the recipe website.
