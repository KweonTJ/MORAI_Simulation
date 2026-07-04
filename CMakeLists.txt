cmake_minimum_required(VERSION 3.0.2)
project(team9_pkg)

find_package(catkin REQUIRED COMPONENTS
  rospy
  std_msgs
  sensor_msgs
  geometry_msgs
  nav_msgs
  visualization_msgs
  tf
  morai_msgs
)

catkin_package(
  CATKIN_DEPENDS
    rospy
    std_msgs
    sensor_msgs
    geometry_msgs
    nav_msgs
    visualization_msgs
    tf
    morai_msgs
)

include_directories(
  ${catkin_INCLUDE_DIRS}
)

catkin_install_python(PROGRAMS
  scripts/gpsimu_parser.py
  scripts/global_path_pub.py
  scripts/local_path_pub.py
  scripts/lidar_clustering.py
  scripts/avoidance_decision.py
  scripts/avoidance_path_planner.py
  scripts/avoidance_pure_pursuit.py
  DESTINATION ${CATKIN_PACKAGE_BIN_DESTINATION}
)
