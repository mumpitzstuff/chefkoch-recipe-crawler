#!/usr/bin/env python3
import argparse
from contextlib import closing
import json
import mimetypes
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


RECIPE_ID_RE = re.compile(r'/rezepte/(\d+)(?:/|$)')
RECIPE_COLUMNS = (
    'url', 'url_fingerprint', 'name', 'description', 'abstract',
    'preparation_time', 'difficulty', 'date', 'rating_avg', 'rating_count',
    'comment_count', 'author_name', 'author_url', 'portions',
)


def create_schema(connection):
    connection.executescript('''
        PRAGMA foreign_keys = ON;

        CREATE TABLE IF NOT EXISTS migration_progress (
            input_path TEXT PRIMARY KEY,
            last_line INTEGER NOT NULL,
            status TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recipes (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            url_fingerprint TEXT,
            name TEXT,
            description TEXT,
            abstract TEXT,
            preparation_time TEXT,
            difficulty TEXT,
            date TEXT,
            rating_avg TEXT,
            rating_count TEXT,
            comment_count TEXT,
            author_name TEXT,
            author_url TEXT,
            portions TEXT,
            durations_json TEXT,
            tags_json TEXT,
            nutrition_json TEXT,
            data_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recipe_images (
            recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            url TEXT NOT NULL,
            image_data BLOB,
            image_mime_type TEXT,
            PRIMARY KEY (recipe_id, position)
        );

        CREATE TABLE IF NOT EXISTS ingredients (
            recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            section TEXT,
            amount TEXT,
            name TEXT,
            url TEXT,
            PRIMARY KEY (recipe_id, position)
        );

        CREATE TABLE IF NOT EXISTS preparation_steps (
            recipe_id TEXT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            text TEXT,
            PRIMARY KEY (recipe_id, position)
        );
    ''')


def download_image(image_url):
    parsed_url = urlsplit(image_url)
    if parsed_url.scheme not in ('http', 'https') or not parsed_url.netloc:
        raise ValueError(f'Unsupported image URL: {image_url!r}')

    request = Request(image_url, headers={'User-Agent': 'chefkoch-recipe-crawler'})
    with urlopen(request, timeout=30) as response:
        content_type = response.headers.get_content_type()
        if content_type == 'application/octet-stream':
            content_type, _ = mimetypes.guess_type(parsed_url.path)
        if not content_type or not content_type.startswith('image/'):
            raise ValueError(
                f'Expected an image from {image_url!r}, received {content_type}'
            )
        chunks = []
        while chunk := response.read(64 * 1024):
            chunks.append(chunk)
        return b''.join(chunks), content_type


def migrate(
    input_path,
    database_path,
    image_mode='none',
    update_existing=False,
    restart=False,
):
    input_path = Path(input_path)
    database_path = Path(database_path)

    if image_mode in ('replace', 'add-new', 'main'):
        update_existing = True

    input_path = input_path.resolve()
    database_path = database_path.resolve()
    progress_key = str(input_path)
    checkpoint_interval = 100

    migrated = 0
    conflict_clause = 'ON CONFLICT(id) DO NOTHING'
    if update_existing:
        conflict_clause = '''
            ON CONFLICT(id) DO UPDATE SET
                url = excluded.url,
                url_fingerprint = excluded.url_fingerprint,
                name = excluded.name,
                description = excluded.description,
                abstract = excluded.abstract,
                preparation_time = excluded.preparation_time,
                difficulty = excluded.difficulty,
                date = excluded.date,
                rating_avg = excluded.rating_avg,
                rating_count = excluded.rating_count,
                comment_count = excluded.comment_count,
                author_name = excluded.author_name,
                author_url = excluded.author_url,
                portions = excluded.portions,
                durations_json = excluded.durations_json,
                tags_json = excluded.tags_json,
                nutrition_json = excluded.nutrition_json,
                data_json = excluded.data_json
        '''
    insert_recipe_sql = f'''
        INSERT INTO recipes (
            id, url, url_fingerprint, name, description, abstract,
            preparation_time, difficulty, date, rating_avg, rating_count,
            comment_count, author_name, author_url, portions,
            durations_json, tags_json, nutrition_json, data_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        {conflict_clause}
    '''

    with closing(sqlite3.connect(database_path)) as connection, connection:
        create_schema(connection)
        if restart:
            connection.execute(
                'DELETE FROM migration_progress WHERE input_path = ?',
                (progress_key,),
            )

        progress_row = connection.execute(
            'SELECT last_line, status FROM migration_progress WHERE input_path = ?',
            (progress_key,),
        ).fetchone()
        resume_line = 0
        if progress_row:
            last_line, status = progress_row
            if status == 'in_progress':
                resume_line = last_line
                print(f'Resuming migration from line {resume_line + 1}')
            elif status == 'complete' and not update_existing:
                resume_line = last_line

        if progress_row is None or progress_row[1] == 'in_progress' or restart:
            connection.execute(
                '''
                INSERT INTO migration_progress (input_path, last_line, status)
                VALUES (?, ?, 'in_progress')
                ON CONFLICT(input_path) DO UPDATE SET
                    last_line = excluded.last_line,
                    status = excluded.status
                ''',
                (progress_key, resume_line),
            )
            connection.commit()

        last_completed_line = resume_line
        completed_lines_since_commit = 0
        try:
            with input_path.open(encoding='utf-8') as input_file:
                for line_number, line in enumerate(input_file, 1):
                    if line_number <= resume_line:
                        continue
                    if not line.strip():
                        last_completed_line = line_number
                        completed_lines_since_commit += 1
                        continue
                    try:
                        recipe = json.loads(line)
                    except json.JSONDecodeError as error:
                        raise ValueError(f'{input_path}:{line_number}: invalid JSON: {error}') from error
                    if not isinstance(recipe, dict):
                        raise ValueError(f'{input_path}:{line_number}: expected a JSON object')

                    url = recipe.get('url')
                    match = RECIPE_ID_RE.search(url) if isinstance(url, str) else None
                    if not match:
                        raise ValueError(f'{input_path}:{line_number}: missing valid recipe URL')
                    recipe_id = match.group(1)

                    ingredients = recipe.get('ingredients', [])
                    preparation = recipe.get('preparation', [])
                    if not isinstance(ingredients, list) or not isinstance(preparation, list):
                        raise ValueError(
                            f'{input_path}:{line_number}: ingredients and preparation must be lists'
                        )

                    recipe_exists = bool(connection.execute(
                        'SELECT 1 FROM recipes WHERE id = ?', (recipe_id,)
                    ).fetchone())

                    if not update_existing and recipe_exists:
                        last_completed_line = line_number
                        completed_lines_since_commit += 1
                        continue

                    # Load existing images from recipe_images if updating
                    existing_images = {}
                    if recipe_exists:
                        for pos, img_url, data, mime in connection.execute(
                            'SELECT position, url, image_data, image_mime_type FROM recipe_images WHERE recipe_id = ?',
                            (recipe_id,)
                        ):
                            if data is not None:
                                existing_images[img_url] = (data, mime)
                                img_match = re.search(r'/bilder/(\d+)/', img_url)
                                if img_match:
                                    existing_images[img_match.group(1)] = (data, mime)

                    # Extract candidate image URLs (up to 10)
                    if image_mode == 'main':
                        candidate_urls = []
                        single_url = recipe.get('image_url')
                        if isinstance(single_url, str) and single_url.strip():
                            candidate_urls = [single_url.strip()]
                    else:
                        raw_image_urls = recipe.get('image_urls')
                        if isinstance(raw_image_urls, list):
                            candidate_urls = [u for u in raw_image_urls if isinstance(u, str) and u.strip()]
                        elif isinstance(raw_image_urls, str) and raw_image_urls.strip():
                            candidate_urls = [raw_image_urls.strip()]
                        else:
                            candidate_urls = []

                        if not candidate_urls and recipe.get('image_url'):
                            single_url = recipe['image_url']
                            if isinstance(single_url, str) and single_url.strip():
                                candidate_urls = [single_url.strip()]

                    candidate_urls = candidate_urls[:10]

                    # Process images according to image_mode
                    processed_images = []
                    for position, img_url in enumerate(candidate_urls, 1):
                        img_data = None
                        img_mime = None
                        img_match = re.search(r'/bilder/(\d+)/', img_url)
                        img_id = img_match.group(1) if img_match else None
                        existing_entry = existing_images.get(img_url) or (existing_images.get(img_id) if img_id else None)

                        if image_mode == 'none':
                            # No pictures downloaded; keep existing data if already in DB
                            if existing_entry:
                                img_data, img_mime = existing_entry
                        elif image_mode == 'download':
                            # Download pictures
                            if existing_entry and not update_existing:
                                img_data, img_mime = existing_entry
                            else:
                                try:
                                    img_data, img_mime = download_image(img_url)
                                except Exception as error:
                                    print(f'Warning: failed to download {img_url} for recipe {recipe_id}: {error}')
                        elif image_mode == 'add-new':
                            # Only new pictures get added
                            if existing_entry and existing_entry[0] is not None:
                                # Existing picture already in DB: keep without re-downloading
                                img_data, img_mime = existing_entry
                            else:
                                # New picture: download
                                try:
                                    img_data, img_mime = download_image(img_url)
                                except Exception as error:
                                    print(f'Warning: failed to download new image {img_url} for recipe {recipe_id}: {error}')
                        elif image_mode in ('replace', 'main'):
                            # Existing pictures replaced + new pictures added
                            try:
                                img_data, img_mime = download_image(img_url)
                            except Exception as error:
                                if existing_entry and existing_entry[0] is not None:
                                    img_data, img_mime = existing_entry
                                print(f'Warning: failed to download {img_url} for recipe {recipe_id}: {error}')

                        processed_images.append((position, img_url, img_data, img_mime))

                    values = [recipe.get(column) for column in RECIPE_COLUMNS]
                    cursor = connection.execute(insert_recipe_sql, (
                        recipe_id, *values,
                        json.dumps(recipe.get('durations'), ensure_ascii=False)
                        if recipe.get('durations') is not None else None,
                        json.dumps(recipe.get('tags'), ensure_ascii=False)
                        if recipe.get('tags') is not None else None,
                        json.dumps(recipe.get('nutrition'), ensure_ascii=False)
                        if recipe.get('nutrition') is not None else None,
                        json.dumps(recipe, ensure_ascii=False),
                    ))
                    if cursor.rowcount == 0:
                        last_completed_line = line_number
                        completed_lines_since_commit += 1
                        continue

                    connection.execute('DELETE FROM recipe_images WHERE recipe_id = ?', (recipe_id,))
                    for pos, img_url, img_data, img_mime in processed_images:
                        connection.execute('''
                            INSERT INTO recipe_images (recipe_id, position, url, image_data, image_mime_type)
                            VALUES (?, ?, ?, ?, ?)
                        ''', (recipe_id, pos, img_url, img_data, img_mime))

                    connection.execute('DELETE FROM ingredients WHERE recipe_id = ?', (recipe_id,))
                    connection.execute(
                        'DELETE FROM preparation_steps WHERE recipe_id = ?', (recipe_id,)
                    )

                    for position, ingredient in enumerate(ingredients, 1):
                        if not isinstance(ingredient, dict):
                            raise ValueError(
                                f'{input_path}:{line_number}: each ingredient must be an object'
                            )
                        connection.execute('''
                            INSERT INTO ingredients (recipe_id, position, section, amount, name, url)
                            VALUES (?, ?, ?, ?, ?, ?)
                        ''', (
                            recipe_id, position, ingredient.get('section'),
                            ingredient.get('amount'), ingredient.get('name'),
                            ingredient.get('url'),
                        ))

                    for position, step in enumerate(preparation, 1):
                        if not isinstance(step, str):
                            raise ValueError(
                                f'{input_path}:{line_number}: each preparation step must be a string'
                            )
                        connection.execute('''
                            INSERT INTO preparation_steps (recipe_id, position, text)
                            VALUES (?, ?, ?)
                        ''', (recipe_id, position, step))
                    migrated += 1
                    last_completed_line = line_number
                    completed_lines_since_commit += 1

                    if completed_lines_since_commit >= checkpoint_interval:
                        connection.execute(
                            '''
                            INSERT INTO migration_progress (input_path, last_line, status)
                            VALUES (?, ?, 'in_progress')
                            ON CONFLICT(input_path) DO UPDATE SET
                                last_line = excluded.last_line,
                                status = excluded.status
                            ''',
                            (progress_key, last_completed_line),
                        )
                        connection.commit()
                        print(
                            f'Migration progress: line {last_completed_line}; '
                            f'{migrated} recipes migrated'
                        )
                        completed_lines_since_commit = 0
        except KeyboardInterrupt:
            connection.execute(
                '''
                INSERT INTO migration_progress (input_path, last_line, status)
                VALUES (?, ?, 'in_progress')
                ON CONFLICT(input_path) DO UPDATE SET
                    last_line = excluded.last_line,
                    status = excluded.status
                ''',
                (progress_key, last_completed_line),
            )
            connection.commit()
            raise

        with input_path.open(encoding='utf-8') as input_file:
            last_line = sum(1 for _ in input_file)
        connection.execute(
            '''
            INSERT INTO migration_progress (input_path, last_line, status)
            VALUES (?, ?, 'complete')
            ON CONFLICT(input_path) DO UPDATE SET
                last_line = excluded.last_line,
                status = excluded.status
            ''',
            (progress_key, last_line),
        )
    return migrated


def main():
    parser = argparse.ArgumentParser(
        description='Migrate Chefkoch recipe JSON Lines into a SQLite database.'
    )
    parser.add_argument('input', type=Path, help='Input recipes JSONL file')
    parser.add_argument(
        '-o', '--output', type=Path, default=Path('recipes.sqlite3'),
        help='SQLite database path (default: recipes.sqlite3)',
    )
    parser.add_argument(
        '--images',
        choices=['none', 'download', 'replace', 'add-new', 'main'],
        default=None,
        help=(
            'Picture handling mode: '
            '"none" (do not download pictures), '
            '"download" (download pictures), '
            '"replace" (update: replace existing pictures with newer versions + add new pictures), '
            '"add-new" (update: only download and add new pictures, keep existing pictures unchanged), '
            '"main" (download only the main picture)'
        ),
    )
    parser.add_argument(
        '--download-images', action='store_true',
        help='Download recipe images (shortcut for --images download)',
    )
    parser.add_argument(
        '--image-update-mode',
        choices=['replace', 'add-new'],
        default=None,
        help='Update mode for pictures: "replace" (default) or "add-new"',
    )
    parser.add_argument(
        '--update-existing', action='store_true',
        help='Update database entries whose recipe IDs already exist',
    )
    parser.add_argument(
        '--restart', action='store_true',
        help='Ignore saved migration progress and start from the first line',
    )
    args = parser.parse_args()

    if args.images:
        image_mode = args.images
    elif args.image_update_mode:
        image_mode = args.image_update_mode
    elif args.download_images:
        image_mode = 'replace' if args.update_existing else 'download'
    else:
        image_mode = 'none'

    count = migrate(
        args.input,
        args.output,
        image_mode=image_mode,
        update_existing=args.update_existing,
        restart=args.restart,
    )
    print(f'Migrated {count} recipes into {args.output}')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nMigration interrupted. Run the same command again to resume.')
