"""Each persona's orb can look its own way (decision 59): colors per part, size, surge, spin, halo, and details."""

from __future__ import annotations

from fakes import TempHome

from qwenbot.personas import OrbLook, PersonaError, Personas


class OrbLookTests(TempHome):
    def setUp(self):
        super().setUp()
        self.personas = Personas(self.home)
        self.personas.seed()
        self.slug = self.personas.list()[0].slug

    def test_qwens_own_look_until_changed_and_a_change_keeps_the_rest(self):
        self.assertEqual(self.personas.get(self.slug).orb, OrbLook())
        self.personas.save({"slug": self.slug, "orb": {"core": "#3dd6ff", "surge_strength": 1.6, "labels": False}})
        look = self.personas.get(self.slug).orb
        self.assertEqual((look.core, look.surge_strength, look.labels, look.shell), ("#3DD6FF", 1.6, False, ""))
        self.personas.save({"slug": self.slug, "orb": {"size": 1.3}})  # only what's given changes
        look = self.personas.get(self.slug).orb
        self.assertEqual((look.core, look.size), ("#3DD6FF", 1.3))
        self.assertIn("orb:", (self.home.personas / f"{self.slug}.yaml").read_text())

    def test_what_isnt_a_color_a_number_in_range_or_a_switch_is_refused(self):
        for bad in ({"core": "blue"}, {"core": "#12345"}, {"size": 3}, {"spin": "fast"}, {"labels": "yes"}):
            with self.assertRaises(PersonaError, msg=str(bad)):
                self.personas.save({"slug": self.slug, "orb": bad})

    def test_an_older_persona_file_gets_the_orb_section_with_its_defaults(self):
        path = self.home.personas / f"{self.slug}.yaml"
        text = path.read_text()
        path.write_text(text[:text.index("\norb:") + 1])  # as an older version wrote it
        changes = self.personas.sync()
        self.assertIn(self.slug, changes)
        self.assertEqual(self.personas.get(self.slug).orb, OrbLook())

    def test_a_duplicate_keeps_the_look(self):
        self.personas.save({"slug": self.slug, "orb": {"rings": "#FF4D8D"}})
        copy = self.personas.duplicate(self.slug, "Second")
        self.assertEqual(copy.orb.rings, "#FF4D8D")
