#!/usr/bin/env python3
import argparse
import json
import re
from pathlib import Path


RECIPE_ID_RE = re.compile(r'/rezepte/(\d+)')


def merge_jsonl(input_paths):
    recipes = {}
    record_count = 0
    for input_path in input_paths:
        with input_path.open(encoding='utf-8') as source:
            for line_number, line in enumerate(source, start=1):
                if not line.strip():
                    continue
                try:
                    recipe = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f'{input_path}:{line_number}: invalid JSON') from error

                if not isinstance(recipe, dict):
                    raise ValueError(f'{input_path}:{line_number}: expected a JSON object')
                match = RECIPE_ID_RE.search(recipe.get('url', ''))
                if not match:
                    raise ValueError(f'{input_path}:{line_number}: missing recipe ID in URL')
                record_count += 1
                recipes[match.group(1)] = recipe

    return recipes, record_count


def main():
    parser = argparse.ArgumentParser(
        description='Merge recipe JSON Lines files, keeping the last record for each recipe ID.'
    )
    parser.add_argument('inputs', nargs='+', type=Path, help='Input JSON Lines files, in precedence order')
    parser.add_argument(
        '-o', '--output', type=Path, default=Path('recipes-merged.jsonl'),
        help='Output JSON Lines file (default: recipes-merged.jsonl)'
    )
    args = parser.parse_args()

    output_path = args.output.resolve()
    if output_path in {input_path.resolve() for input_path in args.inputs}:
        parser.error('output file must be different from every input file')

    try:
        recipes, record_count = merge_jsonl(args.inputs)
        with args.output.open('w', encoding='utf-8') as output:
            for recipe in recipes.values():
                output.write(json.dumps(recipe, ensure_ascii=True) + '\n')
        duplicate_count = record_count - len(recipes)
        print(
            f'Merged {record_count} records into {len(recipes)} unique recipes; '
            f'{duplicate_count} duplicate records replaced.'
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()