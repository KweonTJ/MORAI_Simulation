#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import rospy
from math import sqrt, isfinite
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

        # ★ IMU 수신 전까지 None으로 대기
        self.last_orientation = None

        self.prev_x, self.prev_y = None, None
        self.prev_time = None

        # ★ [속도 튐 방지 파라미터]
        # dt가 너무 작으면 velocity = distance / dt 에서 분모가 너무 작아져 속도가 폭발함
        self.min_dt = rospy.get_param("~min_dt", 0.001)

        # ★ [안전장치]
        # GPS 위치 튐이나 dt 이상으로 속도가 비정상적으로 커지는 것을 방지
        # Pure Pursuit 쪽 max_valid_speed_kph와 맞춰서 기본 80km/h로 제한
        self.max_valid_speed_kph = rospy.get_param("~max_valid_speed_kph", 80.0)
        self.max_valid_speed_mps = self.max_valid_speed_kph / 3.6

        self.proj_UTM = Proj(
            proj='utm',
            zone=52,
            ellps='WGS84',
            preserve_units=False
        )

        self.odom_msg = Odometry()
        self.odom_msg.header.frame_id = 'odom'
        self.odom_msg.child_frame_id = 'base_link'

        # ★ twist 초기값 명시
        self.odom_msg.twist.twist.linear.x = 0.0
        self.odom_msg.twist.twist.linear.y = 0.0
        self.odom_msg.twist.twist.linear.z = 0.0

        rospy.loginfo("GPS_IMU_parser Start")
        rospy.spin()

    def navsat_callback(self, gps_msg):
        # ★ IMU 없이 odom 발행 안 함
        if self.last_orientation is None:
            return    

        self.lat = gps_msg.latitude
        self.lon = gps_msg.longitude
        self.e_o = gps_msg.eastOffset
        self.n_o = gps_msg.northOffset
        self.is_gps = True

        self.convertLL2UTM()

        # 🐻 odom stamp를 먼저 만들고, 속도 계산 dt도 같은 시간 기준으로 사용
        # 🐻 현재 use_sim_time을 쓰지 않으므로 ROS 현재 시간을 odom 시간으로 사용
        current_stamp = rospy.get_rostime()
        current_time = current_stamp.to_sec()

        if self.prev_x is not None and self.prev_y is not None and self.prev_time is not None:
            dt = current_time - self.prev_time

            # ★ [치명적 버그 수정]
            # dt가 너무 조밀할 때 분모 폭발 방지
            # dt가 0 또는 0에 가까우면 velocity = distance / dt 에서 속도가 수천~수만 km/h로 튈 수 있음
            if dt > self.min_dt:
                dx = self.x - self.prev_x
                dy = self.y - self.prev_y

                velocity = sqrt(dx * dx + dy * dy) / dt

                # ★ [안전장치]
                # NaN, inf 방지
                if not isfinite(velocity):
                    velocity = 0.0

                # ★ [안전장치]
                # Pure Pursuit의 max_valid_speed_mps와 싱크 결합
                # 기본값: 시속 80km/h 제한
                if velocity > self.max_valid_speed_mps:
                    velocity = self.max_valid_speed_mps

                self.odom_msg.twist.twist.linear.x = velocity

                # ★ GPS 기반 속도 크기만 사용하므로 y, z 속도는 0으로 고정
                self.odom_msg.twist.twist.linear.y = 0.0
                self.odom_msg.twist.twist.linear.z = 0.0

        self.prev_x, self.prev_y = self.x, self.y
        self.prev_time = current_time

        self.odom_msg.pose.pose.orientation.x = self.last_orientation[0]
        self.odom_msg.pose.pose.orientation.y = self.last_orientation[1]
        self.odom_msg.pose.pose.orientation.z = self.last_orientation[2]
        self.odom_msg.pose.pose.orientation.w = self.last_orientation[3]

        self.odom_msg.header.stamp = current_stamp

        self.odom_pub.publish(self.odom_msg)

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
        if data.orientation.w == 0 and data.orientation.x == 0 and \
           data.orientation.y == 0 and data.orientation.z == 0:
            # ★ IMU 수신 전까지 None으로 대기
            self.last_orientation = None
        else:
            self.last_orientation = (
                data.orientation.x,
                data.orientation.y,
                data.orientation.z,
                data.orientation.w
            )

        self.is_imu = True


if __name__ == '__main__':
    try:
        GPSIMUParser()
    except rospy.ROSInterruptException:
        pass
