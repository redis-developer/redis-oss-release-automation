from typing import Dict, Union

from py_trees.behaviour import Behaviour
from py_trees.composites import Selector, Sequence
from py_trees.decorators import Inverter

from redis_release.bht.behaviours_ami import (
    AwaitDebianPublish,
    DetectReleaseTypeAmi,
    NeedToReleaseAmi,
)
from redis_release.bht.decorators import StatusFlagGuard
from redis_release.bht.state import Package, PackageMeta, ReleaseMeta
from redis_release.bht.tree_factory_generic import GenericPackageFactory
from redis_release.github_client_async import GitHubClientAsync


class AmiFactory(GenericPackageFactory):
    def create_package_release_goal_tree_branch(
        self,
        packages: Dict[str, Package],
        release_meta: ReleaseMeta,
        default_package: Package,
        github_client: GitHubClientAsync,
        package_name: str,
    ) -> Union[Selector, Sequence, Behaviour]:
        package: Package = packages[package_name]

        if "debian" not in packages:
            raise ValueError("debian package not found in packages")

        package_release = self.create_package_release_execute_workflows_tree_branch(
            package, release_meta, default_package, github_client, package_name
        )
        # Gate first, so a skipped release does not wait for debian.
        await_and_release = Sequence(
            f"Await Debian and Release {package_name}",
            memory=False,
            children=[
                AwaitDebianPublish(
                    "Await Debian Publish",
                    package.meta,
                    packages["debian"].meta,
                    packages["debian"].publish,
                    log_prefix=package_name,
                ),
                package_release,
            ],
        )
        return StatusFlagGuard(
            name=None,
            child=Selector(
                f"Package Release {package_name} Goal",
                memory=False,
                children=[
                    Inverter(
                        "Not",
                        self.create_need_to_release_behaviour(
                            f"Need To Release {package_name}?",
                            package.meta,
                            release_meta,
                            log_prefix=package_name,
                        ),
                    ),
                    await_and_release,
                ],
            ),
            container=package.meta.ephemeral,
            flag="root_node_status",
            guard_status=None,
        )

    def create_need_to_release_behaviour(
        self,
        name: str,
        package_meta: PackageMeta,
        release_meta: ReleaseMeta,
        log_prefix: str,
    ) -> Behaviour:
        return NeedToReleaseAmi(name, package_meta, release_meta, log_prefix=log_prefix)

    def create_detect_release_type_behaviour(
        self,
        name: str,
        package_meta: PackageMeta,
        release_meta: ReleaseMeta,
        log_prefix: str,
    ) -> Behaviour:
        return DetectReleaseTypeAmi(
            name, package_meta, release_meta, log_prefix=log_prefix
        )
