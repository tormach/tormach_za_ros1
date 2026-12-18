import rospy

from robot_command.interfaces.ros_node_interface import RosNodeInterface

MASTER_URI = 'http://localhost:11311/'


def test_node_of_forked_process_does_not_reuse_inherited_master_connection(
    monkeypatch,
):
    # the parent (worker node) has talked to the master before forking: its
    # cached proxies hold an open keep-alive connection that the forked
    # interpreter process inherits
    monkeypatch.setenv('ROS_MASTER_URI', MASTER_URI)
    monkeypatch.setattr(rospy.core, '_xmlrpc_cache', {})
    monkeypatch.setattr(rospy.client, '_master_proxy', None)
    monkeypatch.setattr(rospy.client, '_param_server', None)
    rospy.client._init_param_server()
    inherited = rospy.core.xmlrpcapi(MASTER_URI)
    assert rospy.client._param_server.target is inherited
    closed = []
    monkeypatch.setattr(
        inherited, '_ServerProxy__close', lambda: closed.append(True)
    )
    monkeypatch.setattr(rospy, 'init_node', lambda *args, **kwargs: None)

    RosNodeInterface()

    assert closed == [True]
    assert rospy.core.xmlrpcapi(MASTER_URI) is not inherited
    rospy.client._init_param_server()
    assert rospy.client._param_server.target is not inherited
