#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import rospy
import rospkg
from math import cos,sin,pi,sqrt,pow
from geometry_msgs.msg import Point32,PoseStamped
from nav_msgs.msg import Odometry,Path
from morai_msgs.msg import EgoVehicleStatus
import tf

class path_pub :

    def __init__(self):
        rospy.init_node('path_pub', anonymous=True)
        rospy.Subscriber("/odom", Odometry, self.odom_callback)
        rospy.Subscriber("/global_path",Path, self.global_Path_callback)

        self.local_path_pub = rospy.Publisher('/local_path',Path, queue_size=1)
        
        # initialize
        self.global_path_msg=Path()
        self.global_path_msg.header.frame_id='map'
        
        self.is_status=False
        self.local_path_size=60

        self.x = 0
        self.y = 0

        # ★ TF Broadcaster 초기화
        self.br = tf.TransformBroadcaster()


        rate = rospy.Rate(30) # ★ odom 맞춰서 30hz
        while not rospy.is_shutdown():
   
            # ★ 오도메트리와 글로벌 패스 토픽이 모두 정상 수신되었을 때만 연산 시작
            if self.is_status == True and len(self.global_path_msg.poses) > 0:
                local_path_msg=Path()
                # ★ /map을 map으로 수정
                local_path_msg.header.frame_id='map'
                
                x=self.x
                y=self.y
                min_dis=float('inf')
                current_waypoint=-1
                
                for i,waypoint in enumerate(self.global_path_msg.poses) :
                    distance=sqrt(pow(x-waypoint.pose.position.x,2)+pow(y-waypoint.pose.position.y,2))
                    if distance < min_dis :
                        min_dis=distance
                        current_waypoint=i

                # ★ 종점 오버플로우를 간결하게 방지
                if current_waypoint != -1 :
                    if current_waypoint + self.local_path_size > len(self.global_path_msg.poses) :
                        last_local_waypoint = len(self.global_path_msg.poses)
                    else :
                        last_local_waypoint = current_waypoint + self.local_path_size

                    # ★ 새로운 객체를 만들지 않고, 원본 데이터(x, y, z, 회전값) 전체를 손실 없이 그대로 매칭
                    for num in range(current_waypoint, last_local_waypoint):
                        local_path_msg.poses.append(self.global_path_msg.poses[num])

                self.local_path_pub.publish(local_path_msg)

            rate.sleep()


    def odom_callback(self, msg):
        self.is_status=True

        self.x = msg.pose.pose.position.x
        self.y = msg.pose.pose.position.y

        # ★ TF 알고리즘: 실시간 오도메트리 기반의 map -> odom 좌표 변환 브로드캐스팅
        odom_orientation = [
            msg.pose.pose.orientation.x,
            msg.pose.pose.orientation.y,
            msg.pose.pose.orientation.z,
            msg.pose.pose.orientation.w
        ]
        
        self.br.sendTransform(
            (self.x, self.y, 0.0),
            odom_orientation,
            rospy.Time.now(),
            "odom",
            "map"
        )


    def global_Path_callback(self,msg):
        self.global_path_msg = msg       

if __name__ == '__main__':
    try:
        test_track=path_pub()
    except rospy.ROSInterruptException:
        pass
