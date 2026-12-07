import os
from pathlib import Path
import socket
import stat
import time
import traceback
import sys
import typing

import psutil

from . import builder_db
from . import utils


class BuildSpec(typing.NamedTuple):
    """Build specification as read from the database."""
    build_id: int
    build_dir: Path
    sha: str
    features: str
    is_release: bool
    is_expensive: bool

    @classmethod
    def from_row(cls, data: builder_db.Build) -> 'BuildSpec':
        build_id = int(data.build_id)
        return cls(build_id=build_id,
                   build_dir=utils.BUILDS_DIR / str(build_id),
                   sha=str(data.sha),
                   features=data.features,
                   is_release=bool(data.is_release),
                   is_expensive=bool(data.expensive))

    @property
    def build_type(self) -> str:
        # Non-release builds use the `dev-release` cargo profile (release-style
        # optimisations, no LTO, debug-assertions on) so expensive tests run
        # noticeably faster than under the default `dev` profile.  Cargo writes
        # the artefacts to `target/dev-release/` accordingly.
        return 'release' if self.is_release else 'dev-release'

    def __str__(self) -> str:
        ret = f'Build #{self.build_id}: sha={self.sha}'
        if self.is_release:
            ret += ' --relaese'
        if self.features:
            ret += ' --features=' + self.features
        if self.is_expensive:
            ret += ' (inc. expensive)'
        return ret


class BuildFailure(RuntimeError):
    pass


def _is_executable(path: Path) -> bool:
    try:
        attrs = path.stat()
    except OSError:
        return False
    return bool(stat.S_ISREG(attrs.st_mode) and attrs.st_mode & 0o100)


def find_test_executables(profile_dir: Path) -> typing.List[Path]:
    """Returns test executables which cargo built in given profile directory.

    Cargo names test executables `<name>-<hash>` but where it puts them depends
    on its version.  Older versions (e.g. 1.95) put all of them directly in the
    `deps` directory.  Newer versions (e.g. 1.100) put each of them in its own
    `build/<package>/<hash>/out` directory.  The repository may be checked out
    at commits using either so both layouts are handled.

    Args:
        profile_dir: A profile subdirectory of a cargo target directory, e.g.
            `target_expensive/debug`.
    Returns:
        Paths of all the test executables found in the directory.
    """
    found = []

    for path in profile_dir.glob('deps/*'):
        if '.' in path.name:
            continue
        if not _is_executable(path):
            continue
        found.append(path)

    # The `out` directory is also where build scripts and their outputs as
    # well as binaries are stored.  Unlike test executables, none of them are
    # named after the hash of the directory.
    for path in profile_dir.glob('build/*/*/out/*'):
        name = path.name
        dir_hash = path.parent.parent.name
        if '.' in name:
            continue
        if not name.endswith('-' + dir_hash):
            continue
        if not _is_executable(path):
            continue
        found.append(path)

    return sorted(found)


def build_target(spec: BuildSpec, runner: utils.Runner) -> None:
    """Builds and copies artefacts to the build output directory.

    Args:
        spec: The build specification as read from the database.  Based on it,
            the function determines which files were built (most notably whether
            expensive targets were compiled) and where they are located
            (e.g. whether they are in debug or release subdirectories).
        runner: A utils.Runner class used to execute `cp` commands.
    Raises:
        BuildFailure: if build fails
    """
    msg = 'expensive ' if spec.is_expensive else ''
    print(f'Building {msg}target', file=sys.stderr)

    def cargo(*args: typing.Union[str, Path], features: typing.List[str]) -> None:
        cmd = ['cargo', *args]
        if features:
            cmd.append('--features=' + ','.join(features))
        cmd.append('--release' if spec.is_release else '--profile=dev-release')
        if runner(cmd, cwd=utils.REPO_DIR) != 0:
            raise BuildFailure()

    def copy(src_dir: Path, files: typing.Iterable[str], dst_dir: Path) -> None:
        utils.mkdirs(dst_dir)
        for filename in files:
            os.link(src_dir / filename, dst_dir / filename)

    utils.rmdirs(spec.build_dir)

    features = ['rosetta_rpc']
    if spec.features:
        features.extend(spec.features.split(','))
    if runner(('git', 'merge-base', '--is-ancestor',
               '9786eead37abee9097015510d6d17d76f00465ef', '@'),
              cwd=utils.REPO_DIR) == 0:
        features.append('test_features')
    else:
        features.append('adversarial')

    # Be sure to update the build commands in the web UI if you make any changes here!
    # The logic is in the parseTestName function.

    cargo('build', '-pneard', '--bin', 'neard', features=features)

    # For tools (genesis populate, restaked and test contracts) only enable
    # 'nightly' and 'test_features' since other features might not be supported
    # by those packages which results in 'none of the selected packages contains
    # these features' cargo build error
    tools_features = ['test_features']
    if "nightly" in features:
        tools_features.append('nightly')

    # Like "nightly", "protocol_feature_spice" should be propagated to the tests
    # build if it was requested.
    tests_features = tools_features.copy()
    if "protocol_feature_spice" in features:
        tests_features.append("protocol_feature_spice")

    cargo(
        'build',
        '-vv',
        '-pgenesis-populate',
        '-prestaked',
        '-pnear-test-contracts',
        features=tools_features,
    )

    copy(src_dir=utils.REPO_DIR / 'target' / spec.build_type,
         dst_dir=spec.build_dir / 'target',
         files=('neard', 'genesis-populate', 'restaked'))

    src_dir = utils.REPO_DIR / 'runtime' / 'near-test-contracts' / 'res'
    copy(src_dir=src_dir,
         dst_dir=spec.build_dir / 'near-test-contracts',
         files=[name for name in os.listdir(src_dir) if name.endswith('.wasm')])

    if not spec.is_expensive:
        return

    # Make sure there are no left overs from previous builds.  Don't delete
    # the entire directory so we can benefit from incremental building.
    profile_dir = utils.REPO_DIR / 'target_expensive' / spec.build_type
    for path in find_test_executables(profile_dir):
        path.unlink()

    cargo('build',
          '--tests',
          '--target-dir',
          'target_expensive',
          features=tests_features)

    executables = find_test_executables(profile_dir)
    if not executables:
        msg = f'No test executables found in {profile_dir}\n'
        sys.stderr.write(msg)
        runner.stderr.write(msg.encode('utf-8'))
        raise BuildFailure()
    dst_dir = spec.build_dir / 'expensive'
    utils.mkdirs(dst_dir)
    for path in executables:
        os.link(path, dst_dir / path.name)


def wait_for_free_space(server: builder_db.BuilderDB) -> None:
    """Make sure there's enough free space on /datadrive to run a build.

    First, delete oldest finished builds until there's at least 20% of free
    space on /datadrive file system.  This never blocks.

    Then, if there's still less than 50GB of free space, delete cargo target
    directories and wait until enough tests finish that enough free space
    becomes available.  50GB threshold has been chosen to be able to finish any
    build even in the worst circumstances.  Considering that even the largest
    build does not exceed 15GB this should be a safe bet.

    Args:
        server: Database to query for finished tests.
    """
    min_free = 50_000_000_000

    def free_space() -> int:
        return psutil.disk_usage(str(utils.WORKDIR)).free

    def clean_finished(want_free: int) -> bool:
        if free_space() >= want_free:
            return True
        for bid in sorted(server.builds_without_pending_tests()):
            if not server.unassign_finished_build(bid):
                continue
            utils.rmdirs(utils.BUILDS_DIR / str(bid))
            if free_space() >= want_free:
                return True
        return False

    total = psutil.disk_usage(str(utils.WORKDIR)).total
    if clean_finished(max(total // 5, min_free)) or free_space() >= min_free:
        return

    utils.rmdirs(utils.REPO_DIR / 'target', utils.REPO_DIR / 'target_expensive')
    if free_space() >= min_free:
        return

    print(
        'Not enough free space; '
        'waiting for tests to finish to clean up more builds',
        file=sys.stderr)
    while True:
        time.sleep(5)
        if clean_finished(min_free):
            break
    print('Got enough free space; continuing', file=sys.stderr)


def handle_build(server: builder_db.BuilderDB, spec: BuildSpec) -> None:
    """Handles a single build request."""
    print(spec, file=sys.stderr)
    with utils.Runner() as runner:
        success = False
        try:
            if utils.checkout(spec.sha, runner=runner):
                build_target(spec, runner=runner)
                success = True
        except BuildFailure:
            pass
        except Exception:
            runner.log_traceback()

        result = 'succeeded' if success else 'failed'
        print(f'Build #{spec.build_id} {result}', file=sys.stderr)
        runner.stdout.seek(0)
        stdout = runner.stdout.read()
        runner.stderr.seek(0)
        stderr = runner.stderr.read()
    server.update_build_status(spec.build_id, success, out=stdout, err=stderr)


def keep_pulling() -> None:
    ipv4, ip_str = utils.get_ip()
    hostname = socket.gethostname().split('.')[0]
    print(f'Starting builder @ {hostname} ({ip_str} / {ipv4})', file=sys.stderr)

    with builder_db.BuilderDB(ipv4) as server:
        server.handle_restart()
        while True:
            wait_for_free_space(server)
            try:
                new_build = server.get_new_build()
                if new_build:
                    handle_build(server, BuildSpec.from_row(new_build))
                    continue
            except Exception:
                traceback.print_exc()
                server.handle_restart()
            time.sleep(10)


if __name__ == '__main__':
    utils.setup_environ()
    keep_pulling()
