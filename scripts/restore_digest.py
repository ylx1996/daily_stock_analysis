"""Recover the last rolling journal from this workflow, never from a PR or a fork."""
import io
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile


def api(endpoint):
    return subprocess.check_output(['gh', 'api', 'repos/' + os.environ['GITHUB_REPOSITORY'] + endpoint], timeout=20)


def restore(path):
    artifacts = json.loads(api('/actions/artifacts?name=dsa-digest-v1&per_page=20'))['artifacts']
    for artifact in sorted(artifacts, key=lambda a: a['created_at'], reverse=True):
        run = artifact['workflow_run']
        if (artifact['expired'] or run['head_branch'] != 'main'
                or run['head_repository_id'] != run['repository_id']):
            continue
        details = json.loads(api('/actions/runs/' + str(run['id'])))
        if details['event'] != 'workflow_dispatch' or details['path'] != '.github/workflows/00-daily-analysis.yml':
            continue
        data = api(f"/actions/artifacts/{artifact['id']}/zip")
        with ZipFile(io.BytesIO(data)) as archive:
            if archive.getinfo('journal.json').file_size > 16_000_000:
                raise ValueError('Oversized digest journal')
            content = archive.read('journal.json')
        journal = json.loads(content)
        if not isinstance(journal, dict) or not journal:
            raise ValueError('Invalid journal')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        print(f"Restored {len(journal)} editions from run {run['id']}")
        return
    print('No previous journal. Start with this edition.')


if __name__ == '__main__':
    restore(Path('data/digest/journal.json'))
