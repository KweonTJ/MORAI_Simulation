#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from re import I
import rospy
import rospkg
from math import sqrt
#from turtlesim.msg import Pose
from nav_msgs.msg import Odometry


class pathMaker :
    
    def __init__(self, pkg_name, path_name):
        rospy.init_node('path_maker', anonymous=True)
        # listen to /turtle1/pose 
        #rospy.Subscriber("/turtle1/pose", Pose, self.status_callback)
        rospy.Subscriber("odom", Odometry, self.status_callback)

        self.prev_x = 0
        self.prev_y = 0
        self.is_status=False
        
        # ★ 최초 1회만 내 현재 위치를 시작점으로 동기화하기 위한 플래그 변수 추가
        self.is_first = True 

        rospack = rospkg.RosPack()
        pkg_path=rospack.get_path(pkg_name)
        full_path=pkg_path + '/'+path_name+'.txt'
        self.f=open(full_path, 'w')

        # ★ CPU 과부하 방지 및 GPS 30Hz 주기에 최적 매칭하기 위한 Rate 추가
        rate = rospy.Rate(30) 

        while not rospy.is_shutdown():
            if self.is_status==True :
                self.path_make()
            
            # ★ 무한 루프 턴마다 쉬어주어 연산 안정성 보장
            rate.sleep() 

        self.f.close()

    def path_make(self):
        #x=self.status_msg.x
        #y=self.status_msg.y
        x=self.status_msg.pose.pose.position.x
        y=self.status_msg.pose.pose.position.y

        # ★ 첫 시작 시 0,0에서 내 위치까지 선이 튀는 현상 방지 알고리즘 이식
        if self.is_first == True:
            self.prev_x = x
            self.prev_y = y
            self.is_first = False
            # 첫 번째 시작점 데이터 바로 저장
            data='{0}\t{1}\n'.format(x,y)
            self.f.write(data)
            print("write start point : ", x, y)
            return

        distance=sqrt(pow(x-self.prev_x,2)+pow(y-self.prev_y,2))
        if distance >0.3:
            data='{0}\t{1}\n'.format(x,y)
            self.f.write(data)
            self.prev_x=x
            self.prev_y=y
            print("write : ", x,y)
    
    def status_callback(self,msg):
        self.is_status=True
        self.status_msg=msg

if __name__ == '__main__' :
    try:
        p_m=pathMaker("beginner_tutorials", "test")
    except rospy.ROSInternalException:
        pass
