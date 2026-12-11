"""LinX agent harness 打包配置（PEP 420 命名空间包）。"""

from setuptools import find_namespace_packages, setup

setup(
    name="cli-anything-linx",
    version="0.1.0",
    description="Agent-native CLI for LinX (邻讯) — drives the real PySide6 app",
    packages=find_namespace_packages(include=["cli_anything.*"]),
    package_data={"cli_anything.linx": ["skills/*.md"]},
    python_requires=">=3.10",
    install_requires=["click>=8.0", "prompt_toolkit>=3.0"],
    entry_points={
        "console_scripts": ["cli-anything-linx=cli_anything.linx.linx_cli:main"],
    },
)
