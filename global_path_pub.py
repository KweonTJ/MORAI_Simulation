#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import rospkg
from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import Path


class read_path_pub:
    def __init__(self):
        rospy.init_node('read_path_pub')

        self.global_path_pub = rospy.Publisher('/global_path', Path, queue_size=1, latch=True)
        self.global_path_msg = Path()
        self.global_path_msg.header.frame_id = 'map'

        rospack = rospkg.RosPack()
        pkg_path = rospack.get_path('team9_pkg')
        full_path = pkg_path + '/path.txt'

        self.f = open(full_path, 'r')
        lines = self.f.readlines()

        for line in lines:
            tmp = line.split()

            read_pose = PoseStamped()
            read_pose.pose.position.x = float(tmp[0])
            read_pose.pose.position.y = float(tmp[1])
            read_pose.pose.position.z = 0.0
            read_pose.pose.orientation.w = 1.0

            self.global_path_msg.poses.append(read_pose)

        self.f.close()

        # =================================================================
        # [수정] 글로벌 패스 로드 및 발행 준비 완료 시점에 터미널 출력 (단 1회)
        # =================================================================
        rospy.loginfo(f"Successfully loaded {len(self.global_path_msg.poses)} waypoints from path.txt. Start publishing...")

        rate = rospy.Rate(1)

        while not rospy.is_shutdown():
            # 🐻 global_path도 발행 시점의 stamp를 넣어줌
            self.global_path_msg.header.stamp = rospy.get_rostime()

            self.global_path_pub.publish(self.global_path_msg)
            rate.sleep()


if __name__ == '__main__':
    try:
        test_track = read_path_pub()
    except rospy.ROSInterruptException:
        pass
