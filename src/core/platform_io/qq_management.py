"""管理通道只允许明确支持的 OneBot 操作，不提供任意协议调用。"""

READ_ACTIONS = frozenset({
    'get_group_list', 'get_group_info', 'get_group_member_list', 'get_group_admin_permissions',
    'get_group_admin_settings', '_get_group_notice', 'get_essence_msg_list', 'get_group_msg_history', 'get_msg',
    'get_friend_list', 'get_friends_with_category', 'get_stranger_info',
    'get_unidirectional_friend_list', 'get_doubt_friends_add_request', 'get_group_system_msg',
})
SOCIAL_ACTIONS = frozenset({'send_private_msg', 'send_group_msg'})
WRITE_ACTIONS = frozenset({
    'set_friend_add_request', 'set_doubt_friends_add_request', 'set_group_add_request',
    'set_group_ban', 'set_group_whole_ban', 'set_group_kick',
    'set_group_card', 'set_group_name', 'set_group_portrait', 'set_group_remark', 'set_group_special_title',
    'set_group_admin', 'set_group_admin_permissions', 'set_group_admin_receive_verify',
    'set_group_add_option', 'set_group_search', 'set_group_member_invite_policy', 'set_group_robot_add_option',
    'set_group_new_member_history_visibility', 'set_group_member_permissions',
    '_send_group_notice', '_del_group_notice', 'set_essence_msg', 'delete_essence_msg', 'delete_msg',
    'delete_friend', 'set_friend_remark', 'set_friends_category',
})

GROUP_NOTICES = frozenset({'group_increase', 'group_decrease', 'group_admin', 'group_ban', 'group_card'})
