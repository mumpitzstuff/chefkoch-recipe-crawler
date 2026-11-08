import logging
import re

from scrapy.logformatter import LogFormatter


DUPLICATE_RECIPE_RE = re.compile(r'^Duplicate recipe: (\d+)$')


class RecipeLogFormatter(LogFormatter):
    def dropped(self, item, exception, response, spider):
        match = DUPLICATE_RECIPE_RE.match(str(exception))
        if match:
            return {
                'level': logging.DEBUG,
                'msg': 'Dropped duplicate recipe %(recipe_id)s',
                'args': {'recipe_id': match.group(1)},
            }
        return super().dropped(item, exception, response, spider)