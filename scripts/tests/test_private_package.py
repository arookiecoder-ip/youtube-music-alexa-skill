"""Run the packaged controllers in a fresh interpreter, isolated from hosted code."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from zipfile import ZipFile


def test_packaged_playback(tmp_path):
    root = Path(__file__).resolve().parents[2]
    with ZipFile(root / 'alexa-private-skill/musicbox-private-skill.zip') as bundle:
        assert all(Path(name).name != '.env' for name in bundle.namelist())
        bundle.extractall(tmp_path)
    runtime = tmp_path / 'lambda'
    tests = runtime / 'tests'
    tests.mkdir()
    for name in ('test_enqueue_next_stream.py', 'test_private_env.py'):
        shutil.copy(root / 'lambda/tests' / name, tests)
    subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-q'],
                   cwd=runtime, env={**os.environ, 'PYTHONPATH': str(runtime),
                                    'AWS_EC2_METADATA_DISABLED': 'true'}, check=True)


def test_all_invocations_and_manifest_examples_match_server_default():
    root = Path(__file__).resolve().parents[2]
    example = (root / '.env.example').read_text().splitlines()
    default = next(line.split('=', 1)[1] for line in example if line.startswith('SKILL_INVOCATION_NAME='))
    for folder in ('skill-package', 'skill-package-multiuser', 'alexa-private-skill/skill-package-multiuser'):
        skill = root / folder
        locales = json.loads((skill / 'skill.json').read_text())['manifest']['publishingInformation']['locales']
        assert set(locales) == {'en-US', 'en-IN', 'en-AU', 'en-GB', 'en-CA'}
        for locale, info in locales.items():
            model = json.loads((skill / 'interactionModels/custom' / (locale + '.json')).read_text())
            language = model['interactionModel']['languageModel']
            assert language['invocationName'] == default
            assert 'LinkAccountIntent' not in {intent['name'] for intent in language['intents']}
            for phrase in info['examplePhrases']:
                assert phrase == 'Alexa, open ' + default or phrase.startswith('Alexa, ask ' + default + ' to ')
