import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from packaging.requirements import Requirement


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestDebPackaging(unittest.TestCase):
    def test_control_includes_cross_ubuntu_and_audio_dependencies(self):
        control_text = (PROJECT_ROOT / "packaging" / "deb" / "control").read_text(encoding="utf-8")
        depends_line = next(
            (line for line in control_text.splitlines() if line.startswith("Depends:")),
            "",
        )
        for expected in (
            "python3 (>= 3.10)",
            "python3-venv",
            "python3-dev",
            "python3-tk",
            "python3-pyaudio",
            "portaudio19-dev",
            "build-essential",
            "pulseaudio-utils",
            "ca-certificates",
            "python3-gi",
            "python3-gi-cairo",
            "gir1.2-gtk-3.0",
            "gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0",
        ):
            self.assertIn(expected, depends_line)

    def test_shell_scripts_have_valid_posix_syntax(self):
        for rel_path in ("packaging/deb/postinst", "packaging/deb/postrm", "packaging/deb/launcher"):
            script_path = PROJECT_ROOT / rel_path
            result = subprocess.run(
                ["sh", "-n", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"sh -n failed for {rel_path}: {result.stderr}",
            )

    def test_postinst_uses_distro_python_and_validates_existing_venv(self):
        postinst = (PROJECT_ROOT / "packaging" / "deb" / "postinst").read_text(encoding="utf-8")
        self.assertIn("py3versions -d", postinst)
        self.assertIn("--system-site-packages", postinst)
        self.assertIn("PYTHONNOUSERSITE=1", postinst)
        self.assertIn("VENV_PY_MM", postinst)
        self.assertIn("setuptools wheel", postinst)

    def test_launcher_creates_user_env_even_without_env_example(self):
        launcher_src = (PROJECT_ROOT / "packaging" / "deb" / "launcher").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_dir = tmp_path / "app"
            venv_bin = app_dir / ".venv" / "bin"
            config_home = tmp_path / "config"
            venv_bin.mkdir(parents=True)

            stub_python = venv_bin / "python"
            stub_python.write_text("#!/bin/sh\necho \"$@\"\n", encoding="utf-8")
            stub_python.chmod(stub_python.stat().st_mode | stat.S_IXUSR)

            (app_dir / "create_shortcut.py").write_text("", encoding="utf-8")
            (app_dir / "run.py").write_text("", encoding="utf-8")

            test_launcher = tmp_path / "launcher"
            test_launcher.write_text(
                launcher_src.replace("APP_DIR=/opt/ai-interview-copilot", f"APP_DIR={app_dir}"),
                encoding="utf-8",
            )
            test_launcher.chmod(test_launcher.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["XDG_CONFIG_HOME"] = str(config_home)
            result = subprocess.run(
                ["sh", str(test_launcher), "--debug"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            env_file = config_home / "ai-interview-copilot" / ".env"
            self.assertTrue(env_file.is_file())
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            self.assertTrue((config_home / "ai-interview-copilot" / ".shortcuts-installed").is_file())
            self.assertIn("--debug", result.stdout)

    def test_requirements_allow_python_310_through_314_plus(self):
        lines = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        specs = [
            Requirement(line.split("#", 1)[0].strip())
            for line in lines
            if line.split("#", 1)[0].strip()
        ]
        by_name = {req.name.lower(): req for req in specs}

        self.assertNotIn("starlette", by_name)
        for pkg in ("numpy", "onnxruntime", "pyaudio", "fastapi", "pywebview"):
            self.assertIn(pkg, by_name)
            operators = {spec.operator for spec in by_name[pkg].specifier}
            self.assertNotIn("==", operators, f"{pkg} should not be pinned with ==")

        self.assertTrue(by_name["pyaudio"].specifier.contains("0.2.11"))
        self.assertTrue(by_name["pyaudio"].specifier.contains("0.2.14"))
        self.assertTrue(by_name["numpy"].specifier.contains("2.2.6"))
        self.assertTrue(by_name["numpy"].specifier.contains("2.5.4"))
        self.assertTrue(by_name["onnxruntime"].specifier.contains("1.20.1"))
        self.assertTrue(by_name["onnxruntime"].specifier.contains("1.31.0"))


if __name__ == "__main__":
    unittest.main()
