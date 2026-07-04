#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import tf
from math import sqrt, pow
from nav_msgs.msg import Odometry, Path


class path_pub:
    def __init__(self):
        rospy.init_node('path_pub', anonymous=True)

        rospy.Subscriber("/odom", Odometry, self.odom_callback)
        rospy.Subscriber("/global_path", Path, self.global_Path_callback)

        self.local_path_pub = rospy.Publisher('/local_path', Path, queue_size=1)

        self.global_path_msg = Path()
        self.global_path_msg.header.frame_id = 'map'

        self.is_status = False
        self.local_path_size = 60
        self.x = 0
        self.y = 0

        self.br = tf.TransformBroadcaster()

        rate = rospy.Rate(30)

        while not rospy.is_shutdown():
            if self.is_status == True and len(self.global_path_msg.poses) > 0:
                local_path_msg = Path()
                local_path_msg.header.frame_id = 'map'

                # 🐻 local_path도 발행 시점의 stamp를 넣어줌
                local_path_msg.header.stamp = rospy.get_rostime()

                x = self.x
                y = self.y

                min_dis = float('inf')
                current_waypoint = -1

                for i, waypoint in enumerate(self.global_path_msg.poses):
                    distance = sqrt(pow(x - waypoint.pose.position.x, 2) +
                                    pow(y - waypoint.pose.position.y, 2))

                    if distance < min_dis:
                        min_dis = distance
                        current_waypoint = i

                if current_waypoint != -1:
                    if current_waypoint + self.local_path_size > len(self.global_path_msg.poses):
                        last_local_waypoint = len(self.global_path_msg.poses)
                    else:
                        last_local_waypoint = current_waypoint + self.local_path_size

                    for num in range(current_waypoint, last_local_waypoint):
                        local_path_msg.poses.append(self.global_path_msg.poses[num])

                self.local_path_pub.publish(local_path_msg)

            rate.sleep()

    def odom_callback(self, msg):
        self.is_status = True

        self.x = msg.pose.pose.position.x
        self.y = msg.pose.pose.position.y

        odom_orientation = [
            msg.pose.pose.orientation.x,
            msg.pose.pose.orientation.y,
            msg.pose.pose.orientation.z,
            msg.pose.pose.orientation.w
        ]

        # 🐻 TF 시간은 odom 메시지의 header stamp와 맞춤
        stamp = msg.header.stamp
        if stamp == rospy.Time(0):
            stamp = rospy.get_rostime()

        self.br.sendTransform(
            (0.0, 0.0, 0.0),
            (0.0, 0.0, 0.0, 1.0),
            stamp,
            "odom",
            "map"
        )

        self.br.sendTransform(
            (self.x, self.y, 0.0),
            odom_orientation,
            stamp,
            "base_link",
            "odom"
        )

    def global_Path_callback(self, msg):
        self.global_path_msg = msg


if __name__ == '__main__':
    try:
        test_track = path_pub()
    except rospy.ROSInterruptException:
        pass
