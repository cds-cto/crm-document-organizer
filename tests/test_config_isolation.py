import os

from services.config_loader_services import config_loader


def test_config_loader_reads_only_the_empty_test_ini():
    assert os.path.basename(str(config_loader._config_path)) == "empty.ini"
    assert os.environ["CONFIG_INI_PATH"] == str(config_loader._config_path)
    assert config_loader._config.sections() == []
