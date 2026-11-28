"""Shared delivery labels; numerical scoring fields are never modified."""
_WORDS = ('ZERO', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN',
          'EIGHT', 'NINE', 'TEN', 'ELEVEN', 'TWELVE', 'THIRTEEN', 'FOURTEEN',
          'FIFTEEN', 'SIXTEEN', 'SEVENTEEN', 'EIGHTEEN', 'NINETEEN')


def number_word(number):
    number = int(number)
    if 0 <= number < 20:
        return _WORDS[number]
    if 20 <= number < 100:
        tens = ('', '', 'TWENTY', 'THIRTY', 'FORTY', 'FIFTY', 'SIXTY', 'SEVENTY', 'EIGHTY', 'NINETY')
        return tens[number // 10] + ('-' + _WORDS[number % 10] if number % 10 else '')
    if 100 <= number < 1000:
        return _WORDS[number // 100] + ' HUNDRED' + (' ' + number_word(number % 100) if number % 100 else '')
    return str(number)


def outcome_label(outcome):
    runs = outcome.get('runs', 0)
    delivery = outcome.get('delivery') or {}
    if outcome.get('batter_out'):
        completed = delivery.get('completed_runs', outcome.get('completed_runs', runs if outcome.get('wicket_type') == 'Run Out' else 0))
        return 'OUT' + (f', {number_word(completed)} completed' if completed else '')
    if outcome.get('is_extra'):
        extra_type = outcome.get('extra_type', '')
        if extra_type == 'No Ball':
            bat = outcome.get('bat_runs', delivery.get('bat_runs', 0))
            components = outcome.get('extra_components') or {}
            penalty = components.get('No Ball', runs - bat - sum(v for k, v in components.items() if k != 'No Ball'))
            no_ball = 'NO BALL' if penalty <= 1 else f'{number_word(penalty)} NO BALLS'
            parts = [no_ball + (f' + {number_word(bat)}' if bat else '')]
            for kind, count in components.items():
                if count and kind.lower() not in ('no ball', 'noball', 'no_ball', 'nb'):
                    parts.append(f'{number_word(count)} {kind.upper()}')
            return ' + '.join(parts)
        nouns = {'Wide': ('WIDE', 'WIDES'), 'Byes': ('BYE', 'BYES'), 'Leg Bye': ('LEG BYE', 'LEG BYES')}
        if extra_type in nouns:
            singular, plural = nouns[extra_type]
            return ('WIDE' if extra_type == 'Wide' else f'ONE {singular}') if runs == 1 else f'{number_word(runs)} {plural}'
    return 'No Runs' if runs == 0 else number_word(runs)


def delivery_heading(outcome):
    label = outcome_label(outcome)
    speed = outcome.get('delivery_speed_kph')
    return label + (f', {speed:.1f} Km/h' if speed is not None else '') + ', '
