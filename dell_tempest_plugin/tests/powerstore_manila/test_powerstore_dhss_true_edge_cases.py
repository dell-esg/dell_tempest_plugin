# Copyright 2026 Dell Inc.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Granular / edge-case coverage for PowerStore Manila DHSS=True support.

Covers, against a live Manila + PowerStore deployment:

* tenant isolation (one NAS server per share network, no cross-talk)
* concurrency (parallel share creation must yield one NAS server)
* share server lifecycle (teardown, recreate, idempotent teardown)
* network validation and rollback (unsupported network type, IP conflict,
  mixed segments) - no NAS server may be left behind
* multiple subnets and IPv6
* DHSS=False backward compatibility (needs the DHSS=False backend enabled)
* manage / unmanage of shares and snapshots on a DHSS=True share server
* manila-share service restart persistence
* NAS server limit enforcement (needs ``dell_nas_server_limit`` configured)

All Manila resources are removed through ``_cleanup_network`` and every
backend object created directly on the array has its own cleanup.
"""

import ipaddress
import shutil
import subprocess
import time

from tempest.lib.common.utils import data_utils
from tempest.lib import exceptions as lib_exc
from tempest import test

from dell_tempest_plugin.tests.powerstore_manila import powerstore_dhss_base
from dell_tempest_plugin.tests.powerstore_manila.powerstore_dhss_base import (
    GIB)


class _DHSSEdgeBase(powerstore_dhss_base.PowerStoreDHSSBase,
                    test.BaseTestCase):
    """Base for edge-case classes: loads Neutron data + DHSS=True type."""

    __test__ = False

    @classmethod
    def resource_setup(cls):
        super(_DHSSEdgeBase, cls).resource_setup()
        cls.load_neutron_resources()
        cls.share_type = cls.create_share_type(True)

    def servers_for(self, network_id):
        return self.shares_client.list_share_servers(
            {'share_network': network_id})['share_servers']

    def wait_server_status(self, network_id, status):
        def check():
            servers = self.servers_for(network_id)
            return servers if servers and all(
                s['status'] == status for s in servers) else None
        return self.wait_until(check, 600,
                               "share server -> %s" % status)

    def create_backend_nfs(self, nas, size_gb=3):
        """Create FS + NFS export directly on the array; auto-cleaned."""
        name = data_utils.rand_name('zz-ps-dhss-mgd')
        resp = self.ps_request('POST', '/file_system', {
            'name': name, 'size_total': size_gb * GIB,
            'nas_server_id': nas['id']})
        self.assertEqual(201, resp.status_code, resp.text)
        fs_id = resp.json()['id']
        self.addCleanup(self.ps_request, 'DELETE', '/file_system/%s' % fs_id)
        resp = self.ps_request('POST', '/nfs_export', {
            'file_system_id': fs_id, 'path': '/' + name, 'name': name})
        self.assertEqual(201, resp.status_code, resp.text)
        return name, fs_id

    def create_backend_cifs(self, nas, size_gb=3):
        name = data_utils.rand_name('zz-ps-dhss-mgd')
        resp = self.ps_request('POST', '/file_system', {
            'name': name, 'size_total': size_gb * GIB,
            'nas_server_id': nas['id']})
        self.assertEqual(201, resp.status_code, resp.text)
        fs_id = resp.json()['id']
        self.addCleanup(self.ps_request, 'DELETE', '/file_system/%s' % fs_id)
        resp = self.ps_request('POST', '/smb_share', {
            'file_system_id': fs_id, 'path': '/' + name, 'name': name})
        self.assertEqual(201, resp.status_code, resp.text)
        return name, fs_id


# ----------------------------------------------------------------------
# Isolation and concurrency
# ----------------------------------------------------------------------
class TestPowerStoreDHSSIsolation(_DHSSEdgeBase):
    __test__ = True

    def test_two_share_networks_get_independent_nas_servers(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        self.assertNotEqual(share_a['share_server_id'],
                            share_b['share_server_id'])
        nas_a = self.nas_of(share_a)
        nas_b = self.nas_of(share_b)
        self.assertNotEqual(nas_a['id'], nas_b['id'])
        ip_a = nas_a['file_interfaces'][0]['ip_address']
        ip_b = nas_b['file_interfaces'][0]['ip_address']
        self.assertNotEqual(ip_a, ip_b)
        name_a = self.backend_name(share_a['id'])
        name_b = self.backend_name(share_b['id'])
        on_a = {f['name'] for f in self.ps_get(
            '/file_system?nas_server_id=eq.%s&select=name' % nas_a['id'])}
        on_b = {f['name'] for f in self.ps_get(
            '/file_system?nas_server_id=eq.%s&select=name' % nas_b['id'])}
        self.assertIn(name_a, on_a)
        self.assertNotIn(name_b, on_a)
        self.assertIn(name_b, on_b)
        self.assertNotIn(name_a, on_b)
        self.assertEqual(ip_a, self.ip_from_path(
            self.export_paths(share_a['id'])[0]))
        self.assertEqual(ip_b, self.ip_from_path(
            self.export_paths(share_b['id'])[0]))

    def test_access_rule_on_one_network_does_not_touch_the_other(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        rule = self.add_rule(share_a['id'], 'ip', '192.0.2.77', 'rw')
        self.assertEqual('active', rule['state'])
        export_a = self.ps_nfs_export(self.backend_name(share_a['id']))
        export_b = self.ps_nfs_export(self.backend_name(share_b['id']))
        self.assertTrue(self.hosts_contain(
            export_a['read_write_root_hosts'], '192.0.2.77'))
        self.assertEqual([], export_b['read_write_root_hosts'])
        self.assertEqual([], self.rules(share_b['id']))

    def test_deleting_one_network_server_leaves_the_other_intact(self):
        sn_a = self.new_share_network()
        sn_b = self.new_share_network()
        share_a = self.create_share('NFS', sn_a['id'])
        share_b = self.create_share('NFS', sn_b['id'])
        server_a = share_a['share_server_id']
        nas_b = self.nas_of(share_b)
        self.delete_share(share_a['id'])
        self.shares_client.delete_share_server(server_a)
        self.shares_client.wait_for_resource_deletion(server_id=server_a)
        self.assertIsNone(self.ps_nas(server_a))
        self.assertEqual(nas_b['id'], self.nas_of(share_b)['id'])
        self.assertIsNotNone(self.ps_fs(self.backend_name(share_b['id'])))

    def test_parallel_shares_on_new_network_create_one_nas_server(self):
        before = self.ps_nas_names()
        sn = self.new_share_network()
        shares = [self.create_share('NFS' if i % 2 else 'CIFS', sn['id'],
                                    wait=False) for i in range(4)]
        shares = [self.wait_share(s['id']) for s in shares]
        servers = {s['share_server_id'] for s in shares}
        self.assertEqual(1, len(servers), servers)
        self.assertEqual(1, len(self.servers_for(sn['id'])))
        created = self.ps_nas_names() - before
        self.assertEqual(servers, created)

    def test_parallel_new_networks_create_separate_servers(self):
        before = self.ps_nas_names()
        networks = [self.new_share_network() for _ in range(2)]
        shares = [self.create_share('NFS', sn['id'], wait=False)
                  for sn in networks]
        shares = [self.wait_share(s['id']) for s in shares]
        servers = {s['share_server_id'] for s in shares}
        self.assertEqual(2, len(servers))
        self.assertEqual(servers, self.ps_nas_names() - before)
        ips = {self.ip_from_path(self.export_paths(s['id'])[0])
               for s in shares}
        self.assertEqual(2, len(ips))


# ----------------------------------------------------------------------
# Share server lifecycle
# ----------------------------------------------------------------------
class TestPowerStoreDHSSLifecycle(_DHSSEdgeBase):
    __test__ = True

    def test_server_teardown_removes_nas_and_allows_network_delete(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        server_id = share['share_server_id']
        nas = self.nas_of(share)
        self.delete_share(share['id'])
        self.shares_client.delete_share_server(server_id)
        self.shares_client.wait_for_resource_deletion(server_id=server_id)
        self.wait_until(lambda: self.ps_nas(server_id) is None, 120,
                        "NAS server %s removal" % server_id)
        self.assertNotIn(nas['id'], [n['id'] for n in
                                     self.ps_get('/nas_server?select=id')])
        self.shares_client.delete_share_network(sn['id'])
        self.shares_client.wait_for_resource_deletion(sn_id=sn['id'])

    def test_share_network_recreates_new_server_after_teardown(self):
        sn = self.new_share_network()
        first = self.create_share('NFS', sn['id'])
        old_server = first['share_server_id']
        old_nas = self.nas_of(first)
        self.delete_share(first['id'])
        self.shares_client.delete_share_server(old_server)
        self.shares_client.wait_for_resource_deletion(server_id=old_server)
        second = self.create_share('NFS', sn['id'])
        self.assertNotEqual(old_server, second['share_server_id'])
        new_nas = self.nas_of(second)
        self.assertNotEqual(old_nas['id'], new_nas['id'])
        self.assertIsNone(self.ps_nas(old_server))

    def test_share_network_delete_blocked_while_server_exists(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_network, sn['id'])
        self.assertIsNotNone(self.nas_of(share))

    def test_share_server_delete_with_share_is_refused_and_nas_kept(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_server,
                          share['share_server_id'])
        self.assertIsNotNone(self.nas_of(share))
        self.assertIsNotNone(self.ps_fs(self.backend_name(share['id'])))

    def test_teardown_is_idempotent_when_nas_removed_out_of_band(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        server_id = share['share_server_id']
        nas = self.nas_of(share)
        self.delete_share(share['id'])
        self.ps_delete_nas(nas['id'])
        self.assertIsNone(self.ps_nas(server_id))
        self.shares_client.delete_share_server(server_id)
        self.shares_client.wait_for_resource_deletion(server_id=server_id)

    def test_share_server_listed_with_network_and_active_status(self):
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'])
        servers = self.servers_for(sn['id'])
        self.assertEqual([share['share_server_id']],
                         [s['id'] for s in servers])
        self.assertEqual('active', servers[0]['status'])


# ----------------------------------------------------------------------
# Network validation / rollback
# ----------------------------------------------------------------------
class TestPowerStoreDHSSNetworkValidation(_DHSSEdgeBase):
    __test__ = True

    def _assert_failed_server_left_nothing(self, share_id, sn_id, before):
        share = self.wait_share_status_any(share_id, ('error',))
        self.assertEqual('error', share['status'])
        self.wait_server_status(sn_id, 'error')
        self.assertEqual(before, self.ps_nas_names())

    def test_unsupported_geneve_network_is_rejected_without_nas(self):
        net, subnet = self.create_neutron_network(
            '10.250.77.0/28', ('10.250.77.2', '10.250.77.10'))
        sn = self.new_share_network(subnet_id=subnet['id'], net_id=net['id'])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)

    def test_ip_conflict_rolls_back_created_nas_server(self):
        if self.neutron_network.get('provider:network_type') != 'vlan':
            self.skipTest("requires a vlan provider network")
        net, subnet = self.create_neutron_network(
            '10.247.105.0/24', ('10.247.105.50', '10.247.105.50'),
            vlan=347, gateway='10.247.105.1')
        holder = self.ps_request('POST', '/nas_server', {
            'name': data_utils.rand_name('zz-ps-dhss-holder')})
        self.assertEqual(201, holder.status_code, holder.text)
        holder_id = holder.json()['id']
        self.addCleanup(self.ps_delete_nas, holder_id)
        resp = self.ps_request('POST', '/file_interface', {
            'nas_server_id': holder_id, 'ip_address': '10.247.105.50',
            'prefix_length': 24, 'vlan_id': 347,
            'gateway': '10.247.105.1'})
        self.assertEqual(201, resp.status_code, resp.text)
        sn = self.new_share_network(subnet_id=subnet['id'], net_id=net['id'])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)
        self.assertIn(holder.json()['id'],
                      [n['id'] for n in self.ps_get('/nas_server?select=id')])

    def test_subnets_on_different_segments_are_rejected_without_nas(self):
        if self.neutron_network.get('provider:network_type') != 'vlan':
            self.skipTest("requires a vlan provider network")
        net2, subnet2 = self.create_neutron_network(
            '10.247.106.0/24', ('10.247.106.200', '10.247.106.220'),
            vlan=348, gateway='10.247.106.1')
        sn = self.new_share_network(
            extra_subnets=[{'subnet': subnet2['id'], 'net': net2['id']}])
        before = self.ps_nas_names()
        share = self.create_share('NFS', sn['id'], wait=False)
        self._assert_failed_server_left_nothing(share['id'], sn['id'],
                                                before)

    def test_multiple_subnets_on_same_segment_get_one_interface_each(self):
        if not self.neutron_subnet2_id:
            self.skipTest("second IPv4 subnet not available")
        sn = self.new_share_network(
            extra_subnets=[{'subnet': self.neutron_subnet2_id}])
        share = self.create_share('NFS', sn['id'])
        nas = self.nas_of(share)
        ifaces = nas['file_interfaces']
        self.assertEqual(2, len(ifaces), ifaces)
        subnet2 = self.subnets_client.show_subnet(
            self.neutron_subnet2_id)['subnet']
        cidrs = [ipaddress.ip_network(self.neutron_subnet['cidr']),
                 ipaddress.ip_network(subnet2['cidr'])]
        for cidr in cidrs:
            self.assertEqual(1, sum(
                ipaddress.ip_address(i['ip_address']) in cidr
                for i in ifaces))
        locations = self.export_locations(share['id'])
        self.assertEqual({i['ip_address'] for i in ifaces},
                         {self.ip_from_path(l['path']) for l in locations})
        self.assertTrue(any(l['preferred'] for l in locations))
        rule = self.add_rule(share['id'], 'ip', '192.0.2.50', 'rw')
        self.assertEqual('active', rule['state'])
        cifs = self.create_share('CIFS', sn['id'])
        self.assertEqual(2, len(self.export_paths(cifs['id'])))
        self.assertEqual(share['share_server_id'], cifs['share_server_id'])

    def test_ipv6_subnet_is_supported(self):
        if not self.neutron_subnet6_id:
            self.skipTest("IPv6 subnet not available")
        sn = self.new_share_network(subnet_id=self.neutron_subnet6_id)
        share = self.create_share('NFS', sn['id'])
        nas = self.nas_of(share)
        iface = nas['file_interfaces'][0]
        self.assertEqual(6, ipaddress.ip_address(iface['ip_address']).version)
        self.assertEqual(64, iface['prefix_length'])
        path = self.export_paths(share['id'])[0]
        self.assertIn(':/', path)
        self.assertTrue(path.startswith(iface['ip_address']))
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(nas['id'], fs['nas_server_id'])
        rule = self.add_rule(share['id'], 'ip', '2001:db8:1::5', 'rw')
        self.assertEqual('active', rule['state'])


# ----------------------------------------------------------------------
# DHSS=False backward compatibility
# ----------------------------------------------------------------------
class TestPowerStoreDHSSFalseCompat(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def skip_checks(cls):
        super(TestPowerStoreDHSSFalseCompat, cls).skip_checks()

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSFalseCompat, cls).resource_setup()
        if not cls.dhss_false_conf:
            raise cls.skipException(
                "No enabled DHSS=False PowerStore backend in manila.conf")
        cls.false_conf = cls.dhss_false_conf
        cls.false_type = cls.create_share_type(
            False, backend_name=cls.false_conf['backend_name'])
        cls.static_nas = cls.ps_nas(cls.false_conf['nas_server'])
        if not cls.static_nas:
            raise cls.skipException("Configured static NAS server missing")

    def create_static_share(self, protocol='NFS', **kwargs):
        share = self.create_share(
            protocol, None, share_type_id=self.false_type['id'], wait=False,
            **kwargs)
        self.track_share(share['id'])
        return self.wait_share(share['id'])

    def test_dhss_false_nfs_share_uses_configured_nas_server(self):
        before = self.ps_nas_names()
        share = self.create_static_share('NFS')
        self.assertFalse(share.get('share_server_id'))
        name = self.backend_name(share['id'])
        fs = self.ps_fs(name)
        self.assertEqual(self.static_nas['id'], fs['nas_server_id'])
        self.assertEqual(
            self.static_nas['file_interfaces'][0]['ip_address'],
            self.ip_from_path(self.export_paths(share['id'])[0]))
        self.assertEqual(before, self.ps_nas_names())
        self.delete_share(share['id'])
        self.wait_until(lambda: self.ps_fs(name) is None, 120,
                        "filesystem removal")
        self.assertIsNotNone(self.ps_nas(self.false_conf['nas_server']))

    def test_dhss_false_cifs_share_uses_configured_nas_server(self):
        share = self.create_static_share('CIFS')
        self.assertFalse(share.get('share_server_id'))
        name = self.backend_name(share['id'])
        fs = self.ps_fs(name)
        self.assertEqual(self.static_nas['id'], fs['nas_server_id'])
        self.assertIsNotNone(self.ps_smb_share(name))

    def test_dhss_false_access_snapshot_extend_revert(self):
        share = self.create_static_share('NFS')
        name = self.backend_name(share['id'])
        rule = self.add_rule(share['id'], 'ip', '192.0.2.88', 'rw')
        self.assertEqual('active', rule['state'])
        self.assertTrue(self.hosts_contain(
            self.ps_nfs_export(name)['read_write_root_hosts'], '192.0.2.88'))
        snap = self.create_snapshot(share['id'])
        self.shares_client.revert_to_snapshot(share['id'], snap['id'])
        self.wait_share(share['id'])
        self.shares_client.extend_share(share['id'], share['size'] + 1)
        share = self.wait_share(share['id'])
        self.assertEqual((share['size']) * GIB,
                         self.ps_fs(name)['size_total'])

    def test_dhss_false_share_type_with_share_network_ends_in_error(self):
        before = self.ps_nas_names()
        sn = self.new_share_network()
        share = self.create_share(
            'NFS', sn['id'], share_type_id=self.false_type['id'],
            wait=False)
        self.track_share(share['id'])
        share = self.wait_share_status_any(share['id'], ('error',))
        self.assertFalse(share.get('share_server_id'))
        self.assertEqual([], self.servers_for(sn['id']))
        self.assertEqual(before, self.ps_nas_names())

    def test_dhss_false_backend_reports_static_server_capabilities(self):
        pools = self.shares_client.list_pools(detail=True)['pools']
        mine = [p for p in pools if p['name'].split('@')[1].split('#')[0] ==
                self.false_conf['section']]
        self.assertEqual(1, len(mine))
        self.assertEqual('3.0', mine[0]['capabilities']['driver_version'])


# ----------------------------------------------------------------------
# Manage / unmanage on a DHSS=True share server
# ----------------------------------------------------------------------
class TestPowerStoreDHSSManage(_DHSSEdgeBase):
    __test__ = True

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSManage, cls).resource_setup()
        cls.network = cls.create_share_network()
        cls._seed_share = None

    def seed(self):
        cls = type(self)
        if cls._seed_share is None:
            cls._seed_share = self.create_share('NFS', self.network['id'])
        return cls._seed_share

    def _manage(self, protocol, name, nas, expect='available'):
        seed = self.seed()
        ip = nas['file_interfaces'][0]['ip_address']
        path = ('%s:/%s' % (ip, name) if protocol == 'NFS'
                else '\\\\%s\\%s' % (ip, name))
        managed = self._unwrap(self.shares_client.manage_share(
            service_host=seed['host'], protocol=protocol, export_path=path,
            share_type_id=self.share_type['id'],
            share_server_id=seed['share_server_id'],
            name=data_utils.rand_name('ps-dhss-managed')), 'share')
        self.track_share(managed['id'])
        if expect == 'available':
            return self.wait_share(managed['id'])
        return self.wait_share_status_any(managed['id'], (expect,))

    def test_manage_nfs_share_into_share_server(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_nfs(nas, 3)
        managed = self._manage('NFS', name, nas)
        self.assertEqual(3, managed['size'])
        self.assertEqual(self.seed()['share_server_id'],
                         managed['share_server_id'])
        self.assertEqual(
            nas['file_interfaces'][0]['ip_address'],
            self.ip_from_path(self.export_paths(managed['id'])[0]))
        self.assertEqual(name, self.backend_name(managed['id']))

    def test_manage_cifs_share_into_share_server(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_cifs(nas, 3)
        managed = self._manage('CIFS', name, nas)
        self.assertEqual(3, managed['size'])
        self.assertEqual(name, self.backend_name(managed['id']))

    def test_managed_share_supports_extend_access_snapshot_and_delete(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_nfs(nas, 3)
        managed = self._manage('NFS', name, nas)
        self.shares_client.extend_share(managed['id'], 4)
        managed = self.wait_share(managed['id'])
        self.assertEqual(4 * GIB, self.ps_fs(name)['size_total'])
        rule = self.add_rule(managed['id'], 'ip', '192.0.2.99', 'rw')
        self.assertEqual('active', rule['state'])
        self.assertTrue(self.hosts_contain(
            self.ps_nfs_export(name)['read_write_root_hosts'], '192.0.2.99'))
        snap = self.create_snapshot(managed['id'])
        self.delete_snapshot(snap['id'])
        self.delete_share(managed['id'])
        self.wait_until(lambda: self.ps_fs(name) is None, 120,
                        "managed filesystem removal")

    def test_unmanage_share_preserves_backend_filesystem(self):
        nas = self.nas_of(self.seed())
        name, fs_id = self.create_backend_nfs(nas, 3)
        managed = self._manage('NFS', name, nas)
        self.shares_client.unmanage_share(managed['id'])
        self.shares_client.wait_for_resource_deletion(share_id=managed['id'])
        self.assertIsNotNone(self.ps_fs(name))
        self.assertIsNotNone(self.ps_nfs_export(name))
        again = self._manage('NFS', name, nas)
        self.assertEqual(3, again['size'])

    def test_manage_nonexistent_export_ends_in_manage_error(self):
        nas = self.nas_of(self.seed())
        managed = self._manage('NFS', data_utils.rand_name('zz-nope'), nas,
                               expect='manage_error')
        self.assertEqual('manage_error', managed['status'])

    def test_unmanage_and_manage_snapshot_on_share_server_share(self):
        share = self.create_share('NFS', self.network['id'])
        fs = self.ps_fs(self.backend_name(share['id']))
        snap = self.create_snapshot(share['id'])
        children = self.ps_get('/file_system?parent_id=eq.%s&select=name'
                               % fs['id'])
        self.assertEqual(1, len(children))
        provider_location = children[0]['name']
        self.shares_client.unmanage_snapshot(snap['id'])
        self.shares_client.wait_for_resource_deletion(snapshot_id=snap['id'])
        self.assertEqual(1, len(self.ps_get(
            '/file_system?parent_id=eq.%s&select=name' % fs['id'])))
        managed = self._unwrap(self.shares_client.manage_snapshot(
            share['id'], provider_location), 'snapshot')
        managed = self.wait_snapshot(managed['id'])
        self.assertEqual('available', managed['status'])
        self.delete_snapshot(managed['id'])


# ----------------------------------------------------------------------
# Service restart persistence
# ----------------------------------------------------------------------
class TestPowerStoreDHSSServiceRestart(_DHSSEdgeBase):
    __test__ = True

    SERVICE = 'devstack@m-shr.service'

    @classmethod
    def skip_checks(cls):
        super(TestPowerStoreDHSSServiceRestart, cls).skip_checks()
        if not shutil.which('systemctl'):
            raise cls.skipException("systemctl not available")

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSServiceRestart, cls).resource_setup()
        cls.network = cls.create_share_network()

    def _restart(self):
        subprocess.check_call(['sudo', '-n', 'systemctl', 'restart',
                               self.SERVICE])
        time.sleep(30)

    def test_share_server_state_survives_manila_share_restart(self):
        share = self.create_share('NFS', self.network['id'])
        rule = self.add_rule(share['id'], 'ip', '192.0.2.66', 'rw')
        self.assertEqual('active', rule['state'])
        nas = self.nas_of(share)
        names_before = self.ps_nas_names()
        self._restart()
        after = self._unwrap(self.shares_client.get_share(share['id']),
                             'share')
        self.assertEqual('available', after['status'])
        self.assertEqual(nas['id'], self.nas_of(after)['id'])
        new_rule = self.add_rule(share['id'], 'ip', '192.0.2.67', 'rw')
        self.assertEqual('active', new_rule['state'])
        export = self.ps_nfs_export(self.backend_name(share['id']))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.66'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.67'))
        second = self.create_share('NFS', self.network['id'])
        self.assertEqual(share['share_server_id'], second['share_server_id'])
        self.assertEqual(names_before, self.ps_nas_names())
        snap = self.create_snapshot(second['id'])
        self.delete_snapshot(snap['id'])


# ----------------------------------------------------------------------
# NAS server limit (requires dell_nas_server_limit in manila.conf)
# ----------------------------------------------------------------------
class TestPowerStoreDHSSNasServerLimit(_DHSSEdgeBase):
    __test__ = True

    def test_nas_server_limit_blocks_new_share_server(self):
        limit = self.ps['limit']
        if not limit:
            self.skipTest("dell_nas_server_limit is not configured")
        current = len(self.ps_nas_names())
        if current < limit:
            self.skipTest("array has %d NAS servers, limit is %d; set the "
                          "limit equal to the current count" %
                          (current, limit))
        before = self.ps_nas_names()
        sn = self.new_share_network()
        share = self.create_share('NFS', sn['id'], wait=False)
        share = self.wait_share_status_any(share['id'], ('error',))
        self.wait_server_status(sn['id'], 'error')
        self.assertEqual(before, self.ps_nas_names())
