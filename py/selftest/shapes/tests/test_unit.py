import unittest

from nsp.sub import mod
from shp import docs


class TestGreet(unittest.TestCase):
    def setUp(self):
        self.name = "bob"

    def test_greet(self):
        self.assertEqual(mod.greet(self.name), "hello bob")

    def test_triple(self):
        self.assertEqual(docs.triple(2), 6)
