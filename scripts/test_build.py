"""Offline checks for signing validation and artifact collection."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('scripts.build', Path(__file__).with_name('build.py'))
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


class BuildTests(unittest.TestCase):
    def test_partial_secret_group_reports_names_only(self):
        with patch.dict(os.environ, {'KEY': 'private-value'}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'missing: PASSWORD') as error:
                build.secret_group(['KEY', 'PASSWORD'])
            self.assertNotIn('private-value', str(error.exception))

    def test_property_escape(self):
        self.assertEqual(build.property_value(' C:\\test\na=b:測試'),
                         r'\ C\:\\test\na\=b\:\u6e2c\u8a66')
        self.assertEqual(build.property_value('é'), r'\u00e9')

    def make_upstream(self, root, jbr, sdk, intel):
        for folder in ['.github/workflows', 'app/desktop']:
            (root / folder).mkdir(parents=True)
        version, number = jbr
        (root/'.github/workflows/build.yml').write_text('\n'.join(
            f'https://example.test/jbrsdk_jcef-{version}-{p}-{number}.tar.gz{suffix}'
            for p in ['linux-x64', 'windows-aarch64', 'osx-aarch64'] for suffix in ['', '.checksum']))
        (root/'gradle.properties').write_text(
            f'# comment=ignored\n{sdk}\njvm.toolchain.version={version.split(".")[0]}\n')
        (root/'app/desktop/build.gradle.kts').write_text('"macos-x64" -> runtimeOnly(x)' if intel else '')

    def test_plan_follows_upstream_toolchain_and_targets(self):
        cases = [
            (('21.0.11', 'b1163.116'), 'android.compile.sdk=37', True, 'android-37.0'),
            (('25.0.5.1', 'b635.117'), 'android.compile.sdk=37\nandroid.compile.sdk.minor=1', False, 'android-37.1'),
        ]
        for jbr, sdk, intel, platform in cases:
            with self.subTest(jbr=jbr), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.make_upstream(root, jbr, sdk, intel)
                with patch.object(build, 'SRC', root), \
                        patch.dict(os.environ, {'GITHUB_OUTPUT': str(root/'output')}):
                    self.assertEqual(build.jbr_release(), jbr)
                    build.plan()
                outputs = dict(line.split('=', 1) for line in (root/'output').read_text().splitlines())
                targets = [t['target'] for t in json.loads(outputs['matrix'])['include']]
                self.assertEqual(outputs['android_platform'], platform)
                self.assertEqual('macos-x86_64' in targets, intel)
                self.assertEqual(len(targets), 7 if intel else 6)

    def test_ambiguous_or_mismatched_jbr_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.make_upstream(root, ('25.0.5.1', 'b635.117'), 'android.compile.sdk=37', False)
            with patch.object(build, 'SRC', root):
                workflow = root/'.github/workflows/build.yml'
                original = workflow.read_text()
                workflow.write_text(original + '\njbrsdk_jcef-21.0.11-linux-x64-b1.1.tar.gz')
                with self.assertRaisesRegex(RuntimeError, 'Expected one upstream JBR'):
                    build.jbr_release()
                workflow.write_text(original)
                (root/'gradle.properties').write_text('jvm.toolchain.version=26\n')
                with self.assertRaisesRegex(RuntimeError, 'does not match'):
                    build.jbr_release()

    def test_gradle_retry_recovers_from_transient_failure(self):
        failure = build.subprocess.CalledProcessError(1, ['./gradlew', ':task'])
        with patch.object(build, 'gradle', side_effect=[failure, None]) as gradle:
            build.gradle_retry(':task', attempts=2)
        self.assertEqual(gradle.call_count, 2)

    def test_ios_pods_use_direct_install_and_repo_update_fallback(self):
        failure = build.subprocess.CalledProcessError(1, ['pod', 'install'])
        with patch.object(build, 'gradle_retry') as gradle, \
                patch.object(build, 'run', side_effect=[failure, None]) as run:
            build.install_ios_pods()
        self.assertEqual(gradle.call_args_list, [
            unittest.mock.call(':app:shared:application:podspec', attempts=2),
            unittest.mock.call(':app:shared:application:generateDummyFramework', attempts=2),
            unittest.mock.call(':app:ios:patchInfoPlist', attempts=2),
        ])
        self.assertEqual(run.call_args_list, [
            unittest.mock.call('pod', 'install', cwd=build.SRC/'app/ios'),
            unittest.mock.call('pod', 'install', '--repo-update', cwd=build.SRC/'app/ios'),
        ])

    def test_android_phone_and_tv_build_sequentially(self):
        with patch.dict(os.environ, {'TARGET': 'android', 'BUILD_TYPE': 'release'}), \
                patch.object(build, 'gradle') as gradle:
            build.build()
        self.assertEqual(gradle.call_args_list, [
            unittest.mock.call(':app:android:assembleDefaultRelease'),
            unittest.mock.call(':app:android:assembleTvRelease'),
        ])

    def test_android_collection_preserves_flavor_and_abi(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            out = root / 'dist'
            out.mkdir()
            for flavor in ['default', 'tv']:
                folder = root / 'src/app/android/build/outputs/apk' / flavor / 'release'
                folder.mkdir(parents=True)
                elements = []
                for abi in ['arm64-v8a', 'armeabi-v7a', 'x86_64', 'universal']:
                    filename = abi + '.apk'
                    (folder / filename).write_bytes((flavor + abi).encode())
                    filters = [] if abi == 'universal' else [{'filterType': 'ABI', 'value': abi}]
                    elements.append({'outputFile': filename, 'filters': filters})
                (folder / 'output-metadata.json').write_text(json.dumps({'elements': elements}))
            with patch.object(build, 'SRC', root/'src'), patch.object(build, 'OUT', out), \
                    patch.dict(os.environ, {'TARGET': 'android', 'BUILD_TYPE': 'release', 'UPSTREAM_TAG': 'v6.2.0'}):
                build.collect()
            self.assertEqual(len(list(out.glob('*.apk'))), 8)
            self.assertEqual(len(list(out.glob('*.sha256'))), 8)
            self.assertEqual((out/'ani-6.2.0-noad-tv-release-universal.apk').read_bytes(), b'tvuniversal')
            self.assertEqual((out/'ani-6.2.0-noad-release-arm64-v8a.apk').read_bytes(), b'defaultarm64-v8a')

    def test_android_incomplete_abis_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root/'src/app/android/build/outputs/apk/default/release'
            folder.mkdir(parents=True)
            (folder/'output-metadata.json').write_text('{"elements": []}')
            with patch.object(build, 'SRC', root/'src'), patch.object(build, 'OUT', root/'dist'), \
                    patch.dict(os.environ, {'TARGET': 'android', 'BUILD_TYPE': 'release', 'UPSTREAM_TAG': 'v6.2.0'}):
                with self.assertRaisesRegex(RuntimeError, 'Expected universal APK'):
                    build.collect()


if __name__ == '__main__':
    unittest.main()

