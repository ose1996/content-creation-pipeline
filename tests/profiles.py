"""Test profiles. OSEFIT carries a fitness creator's own rules (the people, sign-off and voiceover settings a profile
sets in pipeline.json); the engine's defaults are generic and switched off. Use OSEFIT where a test is about those
rules, and configure the voiceover module with it (voiceover.configure) in setUpModule."""
import copy

GYM_VOICEOVER = {'matching': {'hook_min': 0.8, 'hook_lead': 0.15, 'preamble_words': 6, 'test_prefix': '[Test]'},
 'footage': {'classes': {'hammer curl': ['hammer curls?'],
                         'barbell curl': ['barbell curls?', 'ez[- ]?bar(?: curls?)?'],
                         'rack pull': ['rack[- ]?pulls?'],
                         'deadlift': ['dead[- ]?lifts?'],
                         'pull-up': ['pull[- ]?ups?', 'chin[- ]?ups?'],
                         'curl': ['\\bcurls?\\b', '\\bcurling\\b'],
                         'triceps': ['triceps?', 'push[- ]?downs?'],
                         'lateral raise': ['lateral raises?'],
                         'bench press': ['\\bbench'],
                         'row': ['\\brows?\\b', '\\browing\\b'],
                         'squat': ['\\bsquats?\\b'],
                         'shoulder press': ['shoulder press', 'overhead press']},
             'parents': {'hammer curl': 'curl', 'barbell curl': 'curl'},
             'slow_min': 0.4,
             'lead_max_s': 8.0,
             'tail_max_s': 5.0},
 'templates': {'gym-decision-v1': {'name': 'Gym Decision + Proof',
                                   'beats': [['setup',
                                              'Setup: names the lift and the reason a choice had to be made; the '
                                              'line that explains the situation'],
                                             ['decision_proof',
                                              'Decision + proof: the full why and one real example (the example to '
                                              'protect)'],
                                             ['payoff',
                                              'Payoff: what he changed, why it helped, or what to try next; the '
                                              'actionable advice']]},
               'progress-check-v1': {'name': 'Physique Check-in',
                                     'beats': [['setup', 'Setup: what he is checking or comparing'],
                                               ['observation',
                                                'Observation: one specific visible change or first-person '
                                                'observation'],
                                               ['payoff', 'Payoff: what he is doing next or wants to track']]}},
 'face_first': ['room-take-v1'],
 'opener': {'physique': True},
 'release': {'skip_spacing': True, 'metricool_drafts_after_render': True},
 'label': {'name': 'the OseFit Physique Measurements table',
           'confirmed_property': 'Confirmed by Ose',
           'size_px': 60},
 'drive_folder': 'Voiceover'}

OSEFIT = {"signoff": "Good luck on your journey", "people": {"creator": "Ose", "reviewer": "Dot", "pronoun": "he"},
          "broll": {"physique_opener": True},
          "release": {"spacing_hours": 48},
          "hashtags": {"core": {"muscle": ["#BuildMuscle", "#StayLean"]}, "topic": ["#BackTraining"],
                       "max_per_platform": {"tiktok": 3, "instagram": 4, "youtube": 0}},
          "voiceover": GYM_VOICEOVER, "notion": {"calendar_db": "cal"}}


def osefit(**over) -> dict:
    """A fresh copy of the OSEFIT profile with some keys replaced."""
    return dict(copy.deepcopy(OSEFIT), **over)
