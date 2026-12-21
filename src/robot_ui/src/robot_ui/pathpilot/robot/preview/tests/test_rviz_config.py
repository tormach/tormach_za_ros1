import ruamel.yaml

from robot_ui.pathpilot.robot.preview.rviz_config import RvizConfig


def test_existing_rviz_layout_gains_preview_displays_once(tmp_path):
    default = tmp_path / 'default.rviz'
    default.write_text(
        '''Visualization Manager:
  Displays:
    - {Name: Program Path, Marker Topic: /toolpath_preview/markers}
    - {Name: Program Progress, Marker Topic: /toolpath_preview/progress_markers}
    - {Name: Jog History, Marker Topic: /toolpath_preview/jog_markers}
'''
    )
    custom = tmp_path / 'custom.rviz'
    custom.write_text(
        '''Visualization Manager:
  Displays:
    - {Name: My Display, Marker Topic: /my_markers}
    - {Name: Program Path, Marker Topic: /toolpath_preview/markers}
'''
    )

    config = RvizConfig()
    config.ensurePreviewDisplays(str(custom), str(default))
    first = custom.read_text()
    config.ensurePreviewDisplays(str(custom), str(default))
    assert custom.read_text() == first

    parsed = ruamel.yaml.load(first, Loader=ruamel.yaml.RoundTripLoader)
    displays = parsed['Visualization Manager']['Displays']
    assert [item['Marker Topic'] for item in displays] == [
        '/my_markers',
        '/toolpath_preview/markers',
        '/toolpath_preview/progress_markers',
        '/toolpath_preview/jog_markers',
    ]
