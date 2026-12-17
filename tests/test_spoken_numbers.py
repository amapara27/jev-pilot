import unittest
from types import SimpleNamespace

from app.runtime import spoken_goal


class SpokenNumbers(unittest.TestCase):
    def test_number_words_only_while_badges_show(self):
        shown = SimpleNamespace(numbers=('window', None, 0, []), application_aliases=lambda: {})
        hidden = SimpleNamespace(numbers=None, application_aliases=lambda: {})
        for said, goal in {'click two': 'click 2', 'Click to.': 'Click 2.', 'click number twenty-one': 'click number 21',
                           'tap for': 'tap 4', 'type hello in seven': 'type hello in 7',
                           'type log in to': 'type log in to', 'click Details': 'click Details'}.items():
            with self.subTest(said=said):
                self.assertEqual(spoken_goal(said, shown), goal)
        self.assertEqual(spoken_goal('click two', hidden), 'click two')


if __name__ == '__main__':
    unittest.main()
