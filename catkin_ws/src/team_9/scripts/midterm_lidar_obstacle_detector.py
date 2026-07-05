#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from collections import defaultdict, deque
from math import floor, sqrt

import numpy as np
import rospy
import sensor_msgs.point_cloud2 as pc2
from geometry_msgs.msg import PointStamped
from sensor_msgs.msg import PointCloud2
from visualization_msgs.msg import Marker, MarkerArray


class MidtermLidarObstacleDetector:
    def __init__(self):
        rospy.init_node("midterm_lidar_obstacle_detector")

        self.lidar_topic = rospy.get_param("~lidar_topic", "/velodyne_points")
        self.odom_topic = rospy.get_param("~odom_topic", "/odom")
        self.obstacle_frame = rospy.get_param("~obstacle_frame", "base_link")
        self.obstacle_topic = rospy.get_param(
            "~obstacle_topic",
            "/midterm/confirmed_obstacles",
        )
        self.marker_topic = rospy.get_param(
            "~marker_topic",
            "/midterm/obstacle_markers",
        )

        self.roi_x_min = rospy.get_param("~roi_x_min", 0.3)
        self.roi_x_max = rospy.get_param("~roi_x_max", 16.0)
        self.roi_y_min = rospy.get_param("~roi_y_min", -1.6)
        self.roi_y_max = rospy.get_param("~roi_y_max", 1.6)
        self.roi_z_min = rospy.get_param("~roi_z_min", -0.7)
        self.roi_z_max = rospy.get_param("~roi_z_max", 1.8)
        self.ground_remove_z = rospy.get_param("~ground_remove_z", -0.50)

        self.voxel_size = rospy.get_param("~voxel_size", 0.08)
        self.cluster_tolerance = rospy.get_param("~cluster_tolerance", 0.50)
        self.min_cluster_points = rospy.get_param("~min_cluster_points", 5)
        self.max_cluster_points = rospy.get_param("~max_cluster_points", 5000)
        self.min_cluster_height = rospy.get_param("~min_cluster_height", 0.20)
        self.max_cluster_height = rospy.get_param("~max_cluster_height", 2.2)
        self.min_cluster_top_z = rospy.get_param("~min_cluster_top_z", -0.25)
        self.max_cluster_bottom_z = rospy.get_param("~max_cluster_bottom_z", 0.45)
        self.max_cluster_length = rospy.get_param("~max_cluster_length", 4.8)
        self.max_cluster_width = rospy.get_param("~max_cluster_width", 2.2)

        self.track_match_dist = rospy.get_param("~track_match_dist", 1.0)
        self.track_confirm_count = rospy.get_param("~track_confirm_count", 3)
        self.track_max_miss = rospy.get_param("~track_max_miss", 2)

        self.lidar_offset_x = rospy.get_param("~lidar_offset_x", 0.35)
        self.lidar_offset_y = rospy.get_param("~lidar_offset_y", 0.0)
        self.lidar_offset_z = rospy.get_param("~lidar_offset_z", 0.62)
        self.enable_log = rospy.get_param("~enable_log", True)

        self.tracks = {}
        self.next_track_id = 0

        self.obstacle_pub = rospy.Publisher(
            self.obstacle_topic,
            PointStamped,
            queue_size=20,
        )
        self.marker_pub = rospy.Publisher(
            self.marker_topic,
            MarkerArray,
            queue_size=1,
        )

        rospy.Subscriber(
            self.lidar_topic,
            PointCloud2,
            self.pointcloud_callback,
            queue_size=1,
        )

        rospy.loginfo(
            "[midterm_lidar] lidar=%s obstacle=%s frame=%s",
            self.lidar_topic,
            self.obstacle_topic,
            self.obstacle_frame,
        )
        rospy.spin()

    def pointcloud_callback(self, msg):
        points = np.array(
            [
                [p[0], p[1], p[2]]
                for p in pc2.read_points(
                    msg,
                    field_names=("x", "y", "z"),
                    skip_nans=True,
                )
            ],
            dtype=np.float32,
        )

        if points.size == 0:
            self.update_tracks([])
            self.publish_markers([])
            return

        points = self.filter_roi(points)
        if len(points) == 0:
            self.update_tracks([])
            self.publish_markers([])
            return

        points = self.voxel_downsample(points)
        if len(points) == 0:
            self.update_tracks([])
            self.publish_markers([])
            return

        clusters = self.euclidean_clusters(points)
        detections_map = []
        detection_debug = []

        for cluster in clusters:
            if not self.is_valid_cluster(cluster):
                continue
            centroid_lidar = np.mean(cluster, axis=0)
            detections_map.append(self.lidar_to_base(centroid_lidar))
            detection_debug.append(self.cluster_debug(cluster, centroid_lidar))

        confirmed = self.update_tracks(detections_map)
        self.publish_confirmed_obstacles(confirmed)
        self.publish_markers(confirmed)

        if self.enable_log:
            debug_text = ""
            if detection_debug:
                nearest = min(detection_debug, key=lambda item: item["x"])
                debug_text = (
                    " nearest_lidar=(%.2f,%.2f,%.2f) size=(%.2f,%.2f,%.2f)"
                    % (
                        nearest["x"],
                        nearest["y"],
                        nearest["z"],
                        nearest["x_len"],
                        nearest["y_len"],
                        nearest["z_len"],
                    )
                )
            rospy.loginfo_throttle(
                0.5,
                "[midterm_lidar] roi=%d clusters=%d detections=%d confirmed=%d%s",
                len(points),
                len(clusters),
                len(detections_map),
                len(confirmed),
                debug_text,
            )

    def filter_roi(self, points):
        mask = (
            (points[:, 0] >= self.roi_x_min)
            & (points[:, 0] <= self.roi_x_max)
            & (points[:, 1] >= self.roi_y_min)
            & (points[:, 1] <= self.roi_y_max)
            & (points[:, 2] >= self.roi_z_min)
            & (points[:, 2] <= self.roi_z_max)
            & (points[:, 2] >= self.ground_remove_z)
        )
        return points[mask]

    def voxel_downsample(self, points):
        if self.voxel_size <= 0.0 or len(points) == 0:
            return points
        keys = np.floor(points / self.voxel_size).astype(np.int32)
        _, unique_indices = np.unique(keys, axis=0, return_index=True)
        return points[unique_indices]

    def euclidean_clusters(self, points):
        if len(points) < self.min_cluster_points:
            return []

        cell_size = max(self.cluster_tolerance, 0.05)
        grid = defaultdict(list)
        for idx, point in enumerate(points):
            cell = (int(floor(point[0] / cell_size)), int(floor(point[1] / cell_size)))
            grid[cell].append(idx)

        visited = np.zeros(len(points), dtype=bool)
        clusters = []
        tolerance_sq = self.cluster_tolerance * self.cluster_tolerance

        for start_idx in range(len(points)):
            if visited[start_idx]:
                continue

            visited[start_idx] = True
            queue = deque([start_idx])
            cluster_indices = []

            while queue:
                idx = queue.popleft()
                cluster_indices.append(idx)
                px, py = points[idx][0], points[idx][1]
                base_cell = (int(floor(px / cell_size)), int(floor(py / cell_size)))

                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for near_idx in grid.get((base_cell[0] + dx, base_cell[1] + dy), []):
                            if visited[near_idx]:
                                continue
                            nx, ny = points[near_idx][0], points[near_idx][1]
                            dist_sq = (px - nx) * (px - nx) + (py - ny) * (py - ny)
                            if dist_sq <= tolerance_sq:
                                visited[near_idx] = True
                                queue.append(near_idx)

            if len(cluster_indices) >= self.min_cluster_points:
                clusters.append(points[cluster_indices])

        return clusters

    def is_valid_cluster(self, cluster):
        if len(cluster) < self.min_cluster_points:
            return False
        if len(cluster) > self.max_cluster_points:
            return False

        x_len = float(np.ptp(cluster[:, 0]))
        y_len = float(np.ptp(cluster[:, 1]))
        z_len = float(np.ptp(cluster[:, 2]))
        z_min = float(np.min(cluster[:, 2]))
        z_max = float(np.max(cluster[:, 2]))

        return (
            z_len >= self.min_cluster_height
            and z_len <= self.max_cluster_height
            and z_max >= self.min_cluster_top_z
            and z_min <= self.max_cluster_bottom_z
            and x_len <= self.max_cluster_length
            and y_len <= self.max_cluster_width
        )

    def cluster_debug(self, cluster, centroid):
        return {
            "x": float(centroid[0]),
            "y": float(centroid[1]),
            "z": float(centroid[2]),
            "x_len": float(np.ptp(cluster[:, 0])),
            "y_len": float(np.ptp(cluster[:, 1])),
            "z_len": float(np.ptp(cluster[:, 2])),
        }

    def lidar_to_base(self, point_lidar):
        base_x = float(point_lidar[0]) + self.lidar_offset_x
        base_y = float(point_lidar[1]) + self.lidar_offset_y
        base_z = float(point_lidar[2]) + self.lidar_offset_z
        return np.array([base_x, base_y, base_z], dtype=np.float32)

    def update_tracks(self, detections):
        unmatched_tracks = set(self.tracks.keys())

        for det in detections:
            best_id = None
            best_dist = self.track_match_dist
            for track_id in list(unmatched_tracks):
                track_point = self.tracks[track_id]["point"]
                dist = sqrt(
                    (float(det[0]) - track_point[0]) ** 2
                    + (float(det[1]) - track_point[1]) ** 2
                )
                if dist < best_dist:
                    best_dist = dist
                    best_id = track_id

            if best_id is None:
                self.tracks[self.next_track_id] = {
                    "point": det,
                    "hit": 1,
                    "miss": 0,
                }
                self.next_track_id += 1
            else:
                self.tracks[best_id]["point"] = det
                self.tracks[best_id]["hit"] += 1
                self.tracks[best_id]["miss"] = 0
                unmatched_tracks.discard(best_id)

        dead_ids = []
        for track_id in unmatched_tracks:
            self.tracks[track_id]["miss"] += 1
            if self.tracks[track_id]["miss"] > self.track_max_miss:
                dead_ids.append(track_id)

        for track_id in dead_ids:
            del self.tracks[track_id]

        confirmed = []
        for track_id, track in self.tracks.items():
            if track["hit"] >= self.track_confirm_count and track["miss"] == 0:
                confirmed.append((track_id, track["point"]))
        return confirmed

    def publish_confirmed_obstacles(self, confirmed):
        stamp = rospy.Time.now()
        for _, point in confirmed:
            msg = PointStamped()
            msg.header.stamp = stamp
            msg.header.frame_id = self.obstacle_frame
            msg.point.x = float(point[0])
            msg.point.y = float(point[1])
            msg.point.z = float(point[2])
            try:
                self.obstacle_pub.publish(msg)
            except rospy.ROSException:
                return

    def publish_markers(self, confirmed):
        marker_array = MarkerArray()

        delete_marker = Marker()
        delete_marker.action = Marker.DELETEALL
        marker_array.markers.append(delete_marker)

        stamp = rospy.Time.now()
        for marker_id, (_, point) in enumerate(confirmed):
            marker = Marker()
            marker.header.stamp = stamp
            marker.header.frame_id = self.obstacle_frame
            marker.ns = "midterm_confirmed_obstacles"
            marker.id = marker_id
            marker.type = Marker.CUBE
            marker.action = Marker.ADD
            marker.pose.position.x = float(point[0])
            marker.pose.position.y = float(point[1])
            marker.pose.position.z = float(point[2])
            marker.pose.orientation.w = 1.0
            marker.scale.x = 0.45
            marker.scale.y = 0.45
            marker.scale.z = 0.7
            marker.color.r = 1.0
            marker.color.g = 0.0
            marker.color.b = 0.0
            marker.color.a = 0.85
            marker_array.markers.append(marker)

        try:
            self.marker_pub.publish(marker_array)
        except rospy.ROSException:
            return


if __name__ == "__main__":
    try:
        MidtermLidarObstacleDetector()
    except rospy.ROSInterruptException:
        pass
