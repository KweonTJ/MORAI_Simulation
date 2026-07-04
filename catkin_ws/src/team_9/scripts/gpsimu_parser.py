#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import rospy
from sensor_msgs.msg import Imu
from morai_msgs.msg import GPSMessage
from nav_msgs.msg import Odometry
from pyproj import Proj


class GPSIMUParser:
    def __init__(self):
        rospy.init_node('GPS_IMU_parser', anonymous=True)

        rospy.Subscriber("/gps", GPSMessage, self.navsat_callback, queue_size=1)
        rospy.Subscriber("/imu", Imu, self.imu_callback, queue_size=1)
        self.odom_pub = rospy.Publisher('/odom', Odometry, queue_size=1)

        self.x, self.y = None, None
        self.is_imu = False
        self.is_gps = False
        self.last_orientation = (0.0, 0.0, 0.0, 1.0)

        self.proj_UTM = Proj(proj='utm', zone=52, ellps='WGS84', preserve_units=False)

        self.odom_msg = Odometry()
        self.odom_msg.header.frame_id = 'odom'
        self.odom_msg.child_frame_id = 'base_link'

        rospy.loginfo("GPS_IMU_parser Start")
        rospy.spin()

    def navsat_callback(self, gps_msg):
        # ★ GPS(30Hz)가 들어올 때마다 odom publish
        self.lat = gps_msg.latitude
        self.lon = gps_msg.longitude
        self.e_o = gps_msg.eastOffset
        self.n_o = gps_msg.northOffset
        self.is_gps = True

        self.convertLL2UTM()

        self.odom_msg.pose.pose.orientation.x = self.last_orientation[0]
        self.odom_msg.pose.pose.orientation.y = self.last_orientation[1]
        self.odom_msg.pose.pose.orientation.z = self.last_orientation[2]
        self.odom_msg.pose.pose.orientation.w = self.last_orientation[3]

        self.odom_msg.header.stamp = rospy.get_rostime()
        self.odom_pub.publish(self.odom_msg)

        '''
        ★ 주석 처리
        rospy.loginfo_throttle(
            1.0, "[GPS_IMU_parser] odom @30Hz | x=%.2f y=%.2f | imu_ok=%s",
            self.x if self.x is not None else -1.0,
            self.y if self.y is not None else -1.0, self.is_imu
        )
       '''
       
    def convertLL2UTM(self):
        xy_zone = self.proj_UTM(self.lon, self.lat)
        if self.lon == 0 and self.lat == 0:
            self.x, self.y = 0.0, 0.0
        else:
            self.x = xy_zone[0] - self.e_o
            self.y = xy_zone[1] - self.n_o
        self.odom_msg.pose.pose.position.x = self.x
        self.odom_msg.pose.pose.position.y = self.y
        self.odom_msg.pose.pose.position.z = 0.0

    def imu_callback(self, data):
        # ★ IMU(50Hz)는 publish 트리거로 쓰지 않고 최신 orientation만 저장
        if data.orientation.w == 0 and data.orientation.x == 0 and \
           data.orientation.y == 0 and data.orientation.z == 0:
            self.last_orientation = (0.0, 0.0, 0.0, 1.0)
        else:
            self.last_orientation = (
                data.orientation.x, data.orientation.y,
                data.orientation.z, data.orientation.w
            )
        self.is_imu = True


if __name__ == '__main__':
    try:
        GPSIMUParser()
    except rospy.ROSInterruptException:
        pass
