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

"""Core functional coverage for PowerStore Manila DHSS=True support.

Every test drives real Manila APIs and verifies the result on the PowerStore
array through its REST API.  Resources are tracked and removed by the helpers
in ``powerstore_dhss_base`` (shares, snapshots, share servers, share networks
and any NAS server Manila leaves behind).

See ``powerstore_dhss_base`` for the required Neutron resources.
"""

import ipaddress

from tempest.lib import exceptions as lib_exc
from tempest import test

from dell_tempest_plugin.tests.powerstore_manila import powerstore_dhss_base
from dell_tempest_plugin.tests.powerstore_manila.powerstore_dhss_base import (
    GIB)


class TestPowerStoreDHSSFunctional(powerstore_dhss_base.PowerStoreDHSSBase,
                                   test.BaseTestCase):
    """PowerStore DHSS=True core lifecycle against a live array."""

    @classmethod
    def resource_setup(cls):
        super(TestPowerStoreDHSSFunctional, cls).resource_setup()
        cls.load_neutron_resources()
        cls.share_type = cls.create_share_type(True)
        cls.network = cls.create_share_network()
        cls._seed_share = None

    def seed(self):
        cls = type(self)
        if cls._seed_share is None:
            cls._seed_share = self.create_share('NFS', self.network['id'])
        return cls._seed_share

    # ------------------------------------------------------------------
    # capability reporting
    # ------------------------------------------------------------------
    def test_backend_pool_reports_dhss_capabilities(self):
        pools = self.shares_client.list_pools(detail=True)['pools']
        mine = [p for p in pools
                if p['name'].split('@')[1].split('#')[0] ==
                self.ps['section']]
        self.assertEqual(1, len(mine), pools)
        caps = mine[0]['capabilities']
        self.assertTrue(caps['share_server_multiple_subnet_support'])
        self.assertEqual('NFS_CIFS', caps['storage_protocol'])
        self.assertEqual('3.0', caps['driver_version'])
        self.assertTrue(caps['snapshot_support'])
        self.assertTrue(caps['revert_to_snapshot_support'])
        self.assertTrue(caps['create_share_from_snapshot_support'])
        self.assertGreater(caps['total_capacity_gb'], 0)
        self.assertEqual(self.ps['backend_name'],
                         caps['share_backend_name'])

    # ------------------------------------------------------------------
    # share server / NAS server creation
    # ------------------------------------------------------------------
    def test_share_server_created_for_share_network(self):
        share = self.seed()
        server, details = self.server_of(share)
        self.assertEqual('active', server['status'])
        self.assertEqual(self.network['id'], server['share_network_id'])
        self.assertIn(self.ps['section'], server['host'])
        self.assertEqual(server['id'], details['share_server_name'])
        self.assertEqual(self.nas_of(share)['id'], details['nas_server_id'])

    def test_backend_details_do_not_expose_secrets(self):
        _, details = self.server_of(self.seed())
        allowed = {'share_server_name', 'nas_server_id', 'share_network_id'}
        self.assertTrue(set(details) <= allowed, details)
        for key, value in details.items():
            self.assertNotIn('password', key.lower())
            self.assertNotIn('password', str(value).lower())
            self.assertNotIn(self.ps['password'], str(value))

    def test_nas_server_created_with_nfs_and_smb_services(self):
        share = self.seed()
        server, _ = self.server_of(share)
        nas = self.nas_of(share)
        self.assertEqual(server['id'], nas['name'])
        self.assertEqual('Started', nas['operational_status'])
        self.assertEqual(1, len(nas['nfs_servers']))
        self.assertTrue(nas['nfs_servers'][0]['is_nfsv3_enabled'])
        self.assertFalse(nas['nfs_servers'][0]['is_nfsv4_enabled'])
        self.assertEqual(1, len(nas['smb_servers']))
        smb = nas['smb_servers'][0]
        self.assertTrue(smb['is_standalone'])
        self.assertEqual(server['id'][:15].upper(), smb['netbios_name'])

    def test_file_interface_matches_neutron_allocation(self):
        share = self.seed()
        nas = self.nas_of(share)
        self.assertEqual(1, len(nas['file_interfaces']))
        iface = nas['file_interfaces'][0]
        subnet = self.neutron_subnet
        network = ipaddress.ip_network(subnet['cidr'])
        self.assertIn(ipaddress.ip_address(iface['ip_address']), network)
        self.assertEqual(network.prefixlen, iface['prefix_length'])
        self.assertEqual(subnet['gateway_ip'], iface['gateway'])
        segmentation = self.neutron_network.get('provider:segmentation_id')
        if self.neutron_network.get('provider:network_type') == 'vlan':
            self.assertEqual(segmentation, iface['vlan_id'])
        pools = subnet['allocation_pools']
        in_pool = any(
            ipaddress.ip_address(p['start']) <=
            ipaddress.ip_address(iface['ip_address']) <=
            ipaddress.ip_address(p['end']) for p in pools)
        self.assertTrue(in_pool, "interface IP outside Neutron pool")
        self.assertEqual(
            iface['ip_address'],
            self.ip_from_path(self.export_paths(share['id'])[0]))

    # ------------------------------------------------------------------
    # share provisioning
    # ------------------------------------------------------------------
    def test_nfs_share_filesystem_and_export_on_share_server_nas(self):
        share = self.seed()
        nas = self.nas_of(share)
        locations = self.export_locations(share['id'])
        self.assertEqual(1, len(locations))
        self.assertTrue(locations[0]['preferred'])
        name = self.backend_name(share['id'])
        self.assertRegex(locations[0]['path'], r':/%s$' % name)
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(nas['id'], fs['nas_server_id'])
        self.assertEqual(share['size'] * GIB, fs['size_total'])
        export = self.ps_nfs_export(name)
        self.assertIsNotNone(export)
        self.assertEqual(fs['id'], export['file_system_id'])

    def test_cifs_share_filesystem_and_smb_share_on_share_server_nas(self):
        share = self.create_share('CIFS', self.network['id'])
        nas = self.nas_of(share)
        paths = self.export_paths(share['id'])
        self.assertTrue(paths[0].startswith('\\\\'), paths)
        name = self.backend_name_from_path(paths[0])
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(nas['id'], fs['nas_server_id'])
        smb = self.ps_smb_share(name)
        self.assertIsNotNone(smb)
        self.assertEqual(fs['id'], smb['file_system_id'])
        self.assertEqual(nas['file_interfaces'][0]['ip_address'],
                         self.ip_from_path(paths[0]))

    def test_nfs_and_cifs_shares_share_one_server_and_ip(self):
        nfs = self.seed()
        cifs = self.create_share('CIFS', self.network['id'])
        self.assertEqual(nfs['share_server_id'], cifs['share_server_id'])
        self.assertEqual(
            self.ip_from_path(self.export_paths(nfs['id'])[0]),
            self.ip_from_path(self.export_paths(cifs['id'])[0]))
        self.assertEqual(
            1, len(self.shares_client.list_share_servers(
                {'share_network': self.network['id']})['share_servers']))

    def test_second_share_reuses_existing_nas_server(self):
        first = self.seed()
        before = self.ps_nas_names()
        second = self.create_share('NFS', self.network['id'])
        self.assertEqual(first['share_server_id'],
                         second['share_server_id'])
        self.assertEqual(before, self.ps_nas_names())

    def test_extend_share(self):
        share = self.create_share('NFS', self.network['id'])
        new_size = share['size'] + 1
        self.shares_client.extend_share(share['id'], new_size)
        share = self.wait_share(share['id'])
        self.assertEqual(new_size, share['size'])
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(new_size * GIB, fs['size_total'])

    def test_shrink_share(self):
        share = self.create_share('NFS', self.network['id'], size=5)
        self.shares_client.shrink_share(share['id'], 4)
        share = self.wait_share(share['id'])
        self.assertEqual(4, share['size'])
        fs = self.ps_fs(self.backend_name(share['id']))
        self.assertEqual(4 * GIB, fs['size_total'])

    def test_delete_share_removes_backend_objects_keeps_nas_server(self):
        keep = self.seed()
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        self.assertIsNotNone(self.ps_fs(name))
        self.delete_share(share['id'])
        self.wait_until(lambda: self.ps_fs(name) is None, 120,
                        "filesystem %s removal" % name)
        self.assertIsNone(self.ps_nfs_export(name))
        self.assertIsNotNone(self.nas_of(keep))
        server, _ = self.server_of(keep)
        self.assertEqual('active', server['status'])

    # ------------------------------------------------------------------
    # snapshots
    # ------------------------------------------------------------------
    def test_snapshot_create_and_delete(self):
        share = self.create_share('NFS', self.network['id'])
        fs = self.ps_fs(self.backend_name(share['id']))
        snap = self.create_snapshot(share['id'])
        self.assertEqual(share['id'], snap['share_id'])
        children = self.ps_get('/file_system?parent_id=eq.%s&select=id,name'
                               % fs['id'])
        self.assertEqual(1, len(children), children)
        self.delete_snapshot(snap['id'])
        self.wait_until(
            lambda: not self.ps_get(
                '/file_system?parent_id=eq.%s&select=id' % fs['id']),
            120, "backend snapshot removal")

    def test_create_share_from_snapshot_lands_on_same_nas_server(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('NFS', self.network['id'],
                                  snapshot_id=snap['id'])
        self.assertEqual(share['share_server_id'], clone['share_server_id'])
        name = self.backend_name(clone['id'])
        fs = self.ps_fs(name)
        self.assertIsNotNone(fs)
        self.assertEqual(self.nas_of(share)['id'], fs['nas_server_id'])
        self.assertIsNotNone(self.ps_nfs_export(name))
        self.assertEqual(
            self.ip_from_path(self.export_paths(share['id'])[0]),
            self.ip_from_path(self.export_paths(clone['id'])[0]))

    def test_create_share_from_snapshot_with_larger_size(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('NFS', self.network['id'],
                                  snapshot_id=snap['id'],
                                  size=share['size'] + 2)
        fs = self.ps_fs(self.backend_name(clone['id']))
        self.assertEqual((share['size'] + 2) * GIB, fs['size_total'])

    def test_cifs_share_from_snapshot(self):
        share = self.create_share('CIFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        clone = self.create_share('CIFS', self.network['id'],
                                  snapshot_id=snap['id'])
        name = self.backend_name(clone['id'])
        self.assertIsNotNone(self.ps_smb_share(name))
        self.assertEqual(share['share_server_id'], clone['share_server_id'])

    def test_revert_share_to_snapshot(self):
        share = self.create_share('NFS', self.network['id'])
        snap = self.create_snapshot(share['id'])
        self.shares_client.revert_to_snapshot(share['id'], snap['id'])
        share = self.wait_share(share['id'])
        self.assertEqual('available', share['status'])
        self.assertEqual('available', self.wait_snapshot(snap['id'])['status'])

    # ------------------------------------------------------------------
    # access rules
    # ------------------------------------------------------------------
    def test_nfs_access_rules_rw_ro_cidr_applied_on_backend(self):
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        rw1 = self.add_rule(share['id'], 'ip', '192.0.2.10', 'rw')
        ro = self.add_rule(share['id'], 'ip', '192.0.2.0/24', 'ro')
        rw2 = self.add_rule(share['id'], 'ip', '198.51.100.7', 'rw')
        for rule in (rw1, ro, rw2):
            self.assertEqual('active', rule['state'])
        export = self.ps_nfs_export(name)
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.10'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '198.51.100.7'))
        self.assertTrue(self.hosts_contain(
            export['read_only_hosts'], '192.0.2.0'))

    def test_nfs_access_revoke_updates_backend(self):
        share = self.create_share('NFS', self.network['id'])
        name = self.backend_name(share['id'])
        rule1 = self.add_rule(share['id'], 'ip', '192.0.2.20', 'rw')
        rule2 = self.add_rule(share['id'], 'ip', '192.0.2.21', 'rw')
        self.delete_rule(share['id'], rule1['id'])
        export = self.ps_nfs_export(name)
        self.assertFalse(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.20'))
        self.assertTrue(self.hosts_contain(
            export['read_write_root_hosts'], '192.0.2.21'))
        self.delete_rule(share['id'], rule2['id'])
        export = self.ps_nfs_export(name)
        self.assertEqual([], export['read_write_root_hosts'])
        self.assertEqual([], export['read_only_hosts'])

    def test_cifs_access_administrator_acl_applied_on_backend(self):
        share = self.create_share('CIFS', self.network['id'])
        name = self.backend_name(share['id'])
        smb = self.ps_smb_share(name)
        rule = self.add_rule(share['id'], 'user', 'Administrator', 'rw')
        self.assertEqual('active', rule['state'])
        acl = self.ps_request('POST', '/smb_share/%s/get_acl' % smb['id'])
        self.assertEqual(200, acl.status_code, acl.text)
        self.assertIn('administrator', acl.text.lower())
        self.delete_rule(share['id'], rule['id'])
        acl = self.ps_request('POST', '/smb_share/%s/get_acl' % smb['id'])
        self.assertNotIn('administrator', acl.text.lower())

    def test_cifs_access_unresolvable_user_goes_to_error_then_recovers(self):
        share = self.create_share('CIFS', self.network['id'])
        bad = self.add_rule(share['id'], 'user', 'no_such_local_user', 'rw')
        self.assertEqual('error', bad['state'])
        self.delete_rule(share['id'], bad['id'])
        good = self.add_rule(share['id'], 'user', 'Administrator', 'rw')
        self.assertEqual('active', good['state'])

    def test_nfs_access_user_type_is_rejected(self):
        share = self.create_share('NFS', self.network['id'])
        try:
            rule = self.add_rule(share['id'], 'user', 'alice', 'rw')
        except lib_exc.BadRequest:
            return
        self.assertEqual('error', rule['state'])
        self.delete_rule(share['id'], rule['id'])
        good = self.add_rule(share['id'], 'ip', '192.0.2.30', 'rw')
        self.assertEqual('active', good['state'])

    # ------------------------------------------------------------------
    # negative
    # ------------------------------------------------------------------
    def test_nfs_access_invalid_ip_rejected_by_api(self):
        share = self.create_share('NFS', self.network['id'])
        self.assertRaises(
            lib_exc.BadRequest, self.shares_client.create_access_rule,
            share['id'], access_type='ip', access_to='not-an-ip',
            access_level='rw')

    def test_create_dhss_share_without_share_network_is_rejected(self):
        self.assertRaises(
            lib_exc.BadRequest, self.shares_client.create_share,
            share_protocol='NFS', size=self.TEST_SIZE,
            share_type_id=self.share_type['id'])

    def test_delete_share_server_with_shares_is_refused(self):
        share = self.seed()
        server, _ = self.server_of(share)
        self.assertRaises(lib_exc.Conflict,
                          self.shares_client.delete_share_server,
                          server['id'])
        self.assertIsNotNone(self.ps_nas(server['id']))

    def test_share_below_backend_minimum_size_is_not_scheduled(self):
        before = self.ps_nas_names()
        share = self.create_share('NFS', self.network['id'], size=1,
                                  wait=False)
        share = self.wait_share_status_any(share['id'], ('error',))
        self.assertEqual('error', share['status'])
        self.assertEqual(before, self.ps_nas_names())
