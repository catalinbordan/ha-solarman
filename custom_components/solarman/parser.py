from __future__ import annotations

import re
import bisect
import math
from numbers import Number

from logging import getLogger
from datetime import datetime

from .const import *
from .common import *

_LOGGER = getLogger(__name__)

class ParameterParser:
    def __init__(self):
        self._update_interval = DEFAULT_[UPDATE_INTERVAL]
        self._is_single_code = DEFAULT_[IS_SINGLE_CODE]
        self._code = DEFAULT_[REGISTERS_CODE]
        self._min_span = DEFAULT_[REGISTERS_MIN_SPAN]
        self._max_size = DEFAULT_[REGISTERS_MAX_SIZE]
        self._digits = DEFAULT_[DIGITS]
        self._requests = None
        self._skipped: set[str] = set()
        self._previous_result = {}
        self._pending_result = {}
        self._result = {}

        self.info: dict[str, str] = {}

    async def init(self, path: str, filename: str, parameters: dict):
        profile = await yaml_open(path + filename)

        if "info" in profile:
            self.info = unwrap(profile["info"], "model", parameters[PARAM_[CONF_MOD]])
        
        self.info |= {"filename": filename}

        if "default" in profile and (default := profile["default"]):
            if REQUEST_UPDATE_INTERVAL in default:
                self._update_interval = default[REQUEST_UPDATE_INTERVAL]
            if REQUEST_CODE in default:
                self._code = default[REQUEST_CODE]
            if REQUEST_MIN_SPAN in default:
                self._min_span = default[REQUEST_MIN_SPAN]
            if REQUEST_MAX_SIZE in default:
                self._max_size = default[REQUEST_MAX_SIZE]
            if DIGITS in default:
                self._digits = default[DIGITS]

        if "requests" in profile and "requests_fine_control" in profile:
            _LOGGER.debug("Fine control of request sets is enabled!")
            self._requests = [create_request(get_request_code(r, self._code), r[REQUEST_START], r[REQUEST_END]) for r in profile["requests"]]

        _LOGGER.debug(f"{filename} w/ {'defaults' if 'default' in profile else 'stock values'} for update_interval: {self._update_interval}, code: {self._code}, min_span: {self._min_span}, max_size: {self._max_size}, digits: {self._digits}, parameters: {parameters}")

        table = {r: get_request_code(pr) for pr in profile["requests"] for r in range(pr[REQUEST_START], pr[REQUEST_END] + 1)} if "requests" in profile and not "requests_fine_control" in profile else {}

        self._items: list[dict] = [i for i in sorted([preprocess_descriptions(item, group, table, self._code, parameters) for group in profile["parameters"] for item in group["items"]], key = lambda x: (get_code(x, "read", self._code), max(x["registers"])) if x.get("registers") else (-1, -1)) if enforce_parameters(i, parameters)]

        if (items_codes := [get_code(i, "read", self._code) for i in self._items if "registers" in i]) and (is_single_code := all_same(items_codes)):
            self._is_single_code = is_single_code
            self._code = items_codes[0]

        return self

    def is_valid(self, parameters):
        return "name" in parameters and "rule" in parameters # and "registers" in parameters

    def is_enabled(self, parameters):
        return not "disabled" in parameters or parameters["disabled"] != "force"

    def is_requestable(self, parameters):
        return self.is_valid(parameters) and self.is_enabled(parameters) and parameters["rule"] > 0

    def is_scheduled(self, parameters, runtime):
        return "realtime" in parameters or (runtime % (parameters[REQUEST_UPDATE_INTERVAL] if REQUEST_UPDATE_INTERVAL in parameters else self._update_interval) == 0)

    def default_from_unit_of_measurement(self, parameters):
        return None if (uom := parameters["uom"] if "uom" in parameters else (parameters["unit_of_measurement"] if "unit_of_measurement" in parameters else "")) and re.match(r"\S+", uom) else ""

    def set_state(self, key, state, value = None):
        self._result[key] = (state, value)

    def get_entity_descriptions(self, platform: str | None = None):
        return [i for i in self._items if self.is_valid(i) and self.is_enabled(i) and not "attribute" in i and (i.get("platform") == platform or platform is None)]

    @property
    def skipped(self):
        return sorted(self._skipped)

    def _references(self, source) -> set[str]:
        refs = set()
        if isinstance(source, dict):
            for k, v in source.items():
                if k == "attributes" and isinstance(v, list):
                    refs |= {slugify(x, "sensor") for x in v}
                elif k in ("name_lookup", "lookup") and isinstance(v, str):
                    refs.add(v)
                elif k == "enabled_lookup" and isinstance(v, dict):
                    refs |= set(v)
                else:
                    refs |= self._references(v)
        elif isinstance(source, list):
            for v in source:
                refs |= self._references(v)
        return refs

    def set_disabled(self, is_disabled, depends_on = None):
        """Stop requesting registers of items whose entities are disabled, unless an enabled entity depends on them.
        depends_on maps an entity key to the keys its code reads from the coordinator data (e.g. computed sensors)."""
        if self._requests:
            self._skipped = set()
            return
        depends_on = depends_on or {}
        items = {i["key"]: i for i in self._items if self.is_valid(i) and self.is_enabled(i) and "key" in i}
        disabled = {k for k in items if is_disabled(k)}
        needed, pending = set(), [i for k, i in items.items() if k not in disabled]
        while pending:
            new = []
            for i in pending:
                for r in (self._references(i) | set(depends_on.get(i["key"], ()))) - needed:
                    needed.add(r)
                    if r in items:
                        new.append(items[r])
            pending = new
        skipped = disabled - needed
        if skipped != self._skipped:
            _LOGGER.debug(f"Not requesting {len(skipped)} disabled entit{'y' if len(skipped) == 1 else 'ies'}: {sorted(skipped)}")
        self._skipped = skipped

    def schedule_requests(self, runtime):
        self._result = {}

        if self._requests:
            return self._requests

        registers = []
        values = []

        for i in self._items:
            if self.is_requestable(i) and i["key"] not in self._skipped and self.is_scheduled(i, runtime):
                self.set_state(i["key"], self.default_from_unit_of_measurement(i))
                if "registers" in i:
                    code = get_code(i, "read")
                    for r in sorted(i["registers"]):
                        if (register := (code, r)) and not register in registers:
                            bisect.insort(registers, register)
                    # Registers that make up one value (e.g. the low and high word of a 32-bit power) must be read in the same request,
                    # otherwise the value is put together from two readings taken at different moments. An item with sensors is
                    # made of several values, each with its own registers.
                    for value in ([s.get("registers") or [] for s in i["sensors"]] if "sensors" in i else [i["registers"]]):
                        if len(value) > 1:
                            values.append([(code, r) for r in value])

        if len(registers) == 0:
            return []

        return [create_request(self._code if self._is_single_code else r[0][0], r[0][1], r[-1][1]) for r in self.group_registers(registers, values)]

    def group_registers(self, registers, values):
        """Group sorted registers into requests like before, but never cut between the registers of one value"""
        size = len(registers)
        position = {r: k for k, r in enumerate(registers)}

        # inside[k] is true when a value has registers on both sides of the boundary between registers[k] and registers[k + 1]
        marks = [0] * size
        for value in values:
            if (first := min(position[r] for r in value)) != (last := max(position[r] for r in value)):
                marks[first] += 1
                marks[last] -= 1
        inside, count = [], 0
        for k in range(size):
            count += marks[k]
            inside.append(count > 0)

        groups, start, k = [], 0, 0
        while k < size - 1:
            a, b = registers[k], registers[k + 1]
            cut = None
            if a[0] != b[0]:
                cut = k
            elif b[1] - registers[start][1] >= self._max_size:
                # Too large for one request: cut at the last boundary that doesn't split a value
                if (cut := next((j for j in range(k, start - 1, -1) if not inside[j]), None)) is None:
                    cut = k
                    _LOGGER.debug(f"group_registers: a value spans more than {self._max_size} registers around {a[1]}..{b[1]} and is split")
            elif self._min_span > -1 and b[1] - a[1] > self._min_span and not inside[k]:
                cut = k
            if cut is None:
                k += 1
                continue
            groups.append(registers[start:cut + 1])
            start = cut + 1
            if cut == k:
                k += 1
        groups.append(registers[start:])

        return groups

    def reset(self):
        self._previous_result = {}
        self._pending_result = {}

    def in_range(self, key, value, rule):
        if ((min := rule.get("min")) is not None and value < min) or ((max := rule.get("max")) is not None and value > max):
            _LOGGER.debug(f"{key}: {value} is outside of range: {rule}")
            return False

        return True

    def is_settled(self, key, value, dev):
        previous_value, count = self._pending_result.get(key, (value, 0))
        self._pending_result[key] = (value, count := count + 1 if abs(value - previous_value) <= dev else 1)

        return count >= VALIDATION_SETTLED_COUNT

    def do_validate(self, key, value, rule):
        invalid = 0
        previous_value = None

        if ((min := rule.get("min")) is not None and min > value) or ((max := rule.get("max")) is not None and max < value):
            invalid = 1

        if dev := rule.get("dev"):
            # Deviation that persists is an actual change rather than a glitch, rejecting it would never end
            if (previous_value := self._previous_result.get(key)) is not None and abs(value - previous_value) > dev and not self.is_settled(key, value, dev):
                invalid |= 2
            else:
                self._pending_result.pop(key, None)
                if not invalid:
                    self._previous_result[key] = value
                else:
                    self._previous_result.pop(key, None)

        if invalid > 0 and (message := f"{key} validation failed, triggered by state: {value}{'' if previous_value is None else f' ({previous_value})'} with conditions: {rule}"):
            if "invalidate_all" in rule and ((inv := rule.get("invalidate_all")) is None or invalid & inv):
                raise ValueError(f"Invalidate complete dataset - {message}")
            else:
                _LOGGER.debug(message)

        return invalid == 0

    def process(self, data):
        if data is not None:
            for i in self._items:
                if not (self.is_valid(i) and self.is_enabled(i)):
                    continue

                # Try parsing if the register is present.
                if (registers := i.get("registers")) is None:
                    continue

                # Check that the first register in the definition is within the register set in the raw data.
                if get_start_addr(data, get_code(i, "read"), registers[0]) is not None:
                    try:
                        match i["rule"]:
                            case 1 | 3:
                                self.try_parse_unsigned(data, i)
                            case 2 | 4:
                                self.try_parse_signed(data, i)
                            case 5:
                                self.try_parse_ascii(data, i)
                            case 6:
                                self.try_parse_bits(data, i)
                            case 7:
                                self.try_parse_version(data, i)
                            case 8:
                                self.try_parse_datetime(data, i)
                            case 9:
                                self.try_parse_time(data, i)
                            case 10:
                                self.try_parse_raw(data, i)
                    except Exception as e:
                        _LOGGER.error(f"ParameterParser.try_parse: data: {data}, definition: {i} [{strepr(e)}]")
                        raise

        return self._result

    def _read_registers(self, data, definition):
        code = get_code(definition, "read")
        value = 0
        shift = 0

        if not (registers := definition.get("registers")):
            return None

        for r in registers:
            if (temp := get_addr_value(data, code, r)) is None:
                return None

            value += (temp & 0xFFFF) << shift
            shift += 16

        if (mask := definition.get("mask")) is not None:
            value &= mask

        if (bit := definition.get("bit")) is not None:
            value = (value >> bit) & 1

        if (bitmask := definition.get("bitmask")) is not None:
            value = int((value & bitmask) / bitmask)

        if "lookup" not in definition:
            if (divide := definition.get("divide")) is not None:
                value //= divide

            if (offset := definition.get("offset")) is not None:
                value -= offset

        if (range := definition.get("range")) and not self.in_range(definition["key"], value, range):
            return range.get("default")

        if "lookup" not in definition:
            if (scale := definition.get("scale")) is not None:
                value *= scale

        return value

    def _read_registers_signed(self, data, definition):
        code = get_code(definition, "read")
        magnitude = definition.get("magnitude", False)
        maxint = 0
        value = 0
        shift = 0

        if not (registers := definition.get("registers")):
            return None

        for r in registers:
            if (temp := get_addr_value(data, code, r)) is None:
                return None

            maxint <<= 16
            maxint |= 0xFFFF
            value += (temp & 0xFFFF) << shift
            shift += 16

        if value > (maxint >> 1):
            value = (value - maxint - 1) if not magnitude else -(value & (maxint >> 1))

        if (divide := definition.get("divide")) is not None:
            value //= divide

        if (offset := definition.get("offset")) is not None:
            value -= offset

        if (range := definition.get("range")) and not self.in_range(definition["key"], value, range):
            return range.get("default")

        if (scale := definition.get("scale")) is not None:
            value *= scale

        return value
    
    def _read_registers_custom(self, data, definition):
        value = 0
        variables = {}

        for s in definition["sensors"]:
            operator = s.get("operator")
            isUnary = operator in ["absolute", "abs", "positive", "negative", "clamp", "clip", "limit", "negate", "flip01", "oneminus", "reciprocal", "sign", "round", "floor", "truncate", "trunc", "ceil", "fractional", "fract", "not", "square", "pow2", "root", "sqrt", "percentage", "percent"]
            var = s.get("variable")
            varIsNum = isinstance(var, Number) # returns true for booleans as well, but it's fine, it'll be cast into a number later

            if not ((registers := s.get("registers")) or isUnary or var or varIsNum):
                continue

            if not ((registers and (n := self._read_registers(data, s) if not "signed" in s else self._read_registers_signed(data, s)) is not None) or isUnary or var or varIsNum):
                return None

            # accept both a previously defined variable or a plain number
            if (isinstance(var, str) and var in variables) or varIsNum:
                if not registers:
                    n = variables[var] if not varIsNum else float(var) # replace n with the specified variable if no registers where given
                else:
                    value = variables[var] if not varIsNum else float(var) # replace value otherwise

            if (m := s.get("multiply")) and (c := self._read_registers(data, m) if not "signed" in m else self._read_registers_signed(data, m)) is not None:
                n *= c

            if (validation := s.get("validation")) is not None and not self.do_validate(registers, n, validation):
                if (d := validation.get("default")) is None:
                    continue
                n = d

            match operator:
                case "add" | "addition": # add n to value
                    value += n
                case "subtract" | "sub" | "difference" | "diff": # subtract n from value
                    value -= n
                case "rsubtract" | "rsub" | "rdifference" | "rdiff": # subtract value from n
                    value = n - value
                case "multiply" | "mul" | "product": # multiply value by n
                    value *= n
                case "divide" | "div" | "ratio" | "division" if n != 0: # divide value by n
                    value /= n
                case "rdivide" | "rdiv" | "rratio" | "rdivision" if value != 0: # divide n by value (can also be achieved in combination with reciprocal)
                    value = n / value
                case "modulus" | "mod" if n != 0: # remainder of value divided by n
                    value %= n
                case "rmodulus" | "rmod" if value != 0: # remainder of n divided by value
                    value = n % value
                case "maximum" | "max": # keep the larger of value and n
                    value = max(value, n)
                case "minimum" | "min": # keep the smaller of value and n
                    value = min(value, n)
                case "average" | "avg" | "mean": # arithmetic mean between value and n
                    value = (value + n) * 0.5
                case "absolute" | "abs": # remove the sign of value
                    value = abs(value)
                case "positive": # clamp to positive values only (can also be achieved with clamp)
                    value = max(value, 0)
                case "negative": # clamp to negative values only (can also be achieved with clamp)
                    value = min(value, 0)
                case "clamp" | "clip" | "limit": # clamp value between given constants
                    isList = isinstance(bounds := s.get("bounds"), (list, tuple))
                    if isinstance(bounds, Number) or (isList and len(bounds) == 1):
                        bounds = bounds[0] if isList else bounds # a number and a list/tuple with 1 item are considered equivalent
                        bounds = [min(0.0, float(bounds)), max(0.0, float(bounds))] # if only one value is provided, assume the other one to be 0
                    elif not bounds:
                        continue # empty list/tuple or null (None), do nothing

                    bounds[0] = -math.inf if bounds[0] is None else float(bounds[0]) # null (None) means no lower limit, and boolean gets parsed to 0 or 1
                    bounds[1] = math.inf if bounds[1] is None else float(bounds[1]) # null (None) means no upper limit, and boolean gets parsed to 0 or 1
                    bounds = [min(bounds[0], bounds[1]), max(bounds[0], bounds[1])] # order indipendence

                    value = min(max(bounds[0], value), bounds[1])
                case "negate": # swap the sign (inverted keyword doesn't work in this case)
                    value = -value
                case "flip01" | "oneminus": # invert a 0-1 value
                    value = 1 - value
                case "reciprocal" if value != 0: # reciprocal (or multiplicative inverse) of value
                    value = 1 / value
                case "sign": # return only the sign of value
                    value = (value > 0) - (value < 0)
                case "round": # rounds value to the nearest integer
                    value = math.floor(value + 0.5) # avoids the "round half to even" behavior of python's round function
                case "floor" | "truncate" | "trunc": # removes the fractional part
                    value = math.floor(value)
                case "ceil": # rounds value to the higher integer
                    value = math.ceil(value)
                case "fractional" | "fract": # returns only the fractional part
                    value -= int(value)
                case "greater" | "gt" | "above": # 1 if value is greater than n, otherwise 0
                    value = int(value > n)
                case "less" | "lt" | "below": # 1 if n is greater than value, otherwise 0
                    value = int(value < n)
                case "equal" | "eq" | "match": # 1 if value and n are equal, otherwise 0
                    if isinstance(tolerance := s.get("tolerance"), Number) and not isinstance(tolerance, bool):
                        tolerance = abs(tolerance) # negative tolerance makes no sense
                    else:
                        tolerance = 1e-6 # default tolerance
                    value = int(abs(value - n) < tolerance)
                # ne, ge, le can be achieved in combination with "not"
                case "and": # logical AND, returns binary value
                    value, n = value != 0, n != 0
                    value = int(value and n)
                case "or": # logical OR, returns binary value
                    value, n = value != 0, n != 0
                    value = int(value or n)
                case "xor": # logical XOR (exclusive or), returns binary value
                    value, n = value != 0, n != 0
                    value = int(value != n)
                case "not": # logical NOT, returns binary value
                    value = int(value == 0)
                case "variation" | "spread" if max(value, n) != 0: # proportional difference between value and n, returns a 0-1 value
                    value = abs(value - n) / max(value, n)
                case "distance" | "dist": # can also be achieved with subtract + absolute
                    value = abs(value - n)
                case "square" | "pow2": # value squared (can also be achieved by multipling with the same register)
                    value = value * value
                case "root" | "sqrt" if value > 0: # square root of value
                    value = math.sqrt(value)
                case "magnitude" | "hypot" if (value != 0 or n != 0): # vector magnitude of (value, n)
                    value = math.sqrt(value * value + n * n)
                case "harmonic" | "harm" if (value != 0 and n != 0): # harmonic mean between value and n
                    value = 2 / (1 / value + 1 / n)
                case "geometric" | "geom" if value * n > 0: # geometric mean between value and n (can also be achieved by combining multiply + sqrt)
                    value = math.sqrt(value * n)
                case "balance" if max(value, n) != 0: # ratio min over max, proportional difference between min and max, returns a 0-1 value
                    value = min(value, n) / max(value, n)
                case "percentage" | "percent": # transform a 0-1 value into a classic percentage
                    value *= 100
                case _: # add n to value
                    value += n

            if (var_define := s.get("define")):
                variables[var_define] = value
                value = 0 # reset value

        return value

    def try_parse_unsigned(self, data, definition):
        if (value := self._read_registers(data, definition) if not "sensors" in definition else self._read_registers_custom(data, definition)) is None:
            return

        if "uint" in definition and value < 0:
            value = 0

        key = definition["key"]

        if "lookup" in definition:
            self.set_state(key, lookup_value(value, definition["lookup"]), int(value) if len(definition["registers"]) == 1 else list(split_p16b(value)))
            return

        if (validation := definition.get("validation")) is not None and not self.do_validate(key, value, validation):
            if (d := validation.get("default")) is None:
                return
            value = d

        self.set_state(key, get_number(value, get_or_def(definition, DIGITS, self._digits)))

        if (a := definition.get("attributes")) is not None and "value" in a:
            self.set_state(key, self._result[key][0], int(value))

    def try_parse_signed(self, data, definition):
        if (value := self._read_registers_signed(data, definition) if not "sensors" in definition else self._read_registers_custom(data, definition)) is None:
            return

        if definition.get("inverted"):
            value = -value

        key = definition["key"]

        if (validation := definition.get("validation")) is not None and not self.do_validate(key, value, validation):
            if (d := validation.get("default")) is None:
                return
            value = d

        self.set_state(key, get_number(value, get_or_def(definition, DIGITS, self._digits)))

    def try_parse_ascii(self, data, definition):
        code = get_code(definition, "read")
        value = ""

        for r in definition["registers"]:
            if (temp := get_addr_value(data, code, r)) is None:
                return

            temp = chr(temp >> 8) + chr(temp & 0xFF)
            if "reverse_bytes" in definition:
                temp = temp[::-1]

            value += temp

        self.set_state(definition["key"], value)

    def try_parse_bits(self, data, definition):
        code = get_code(definition, "read")
        value = []

        for r in definition["registers"]:
            if (temp := get_addr_value(data, code, r)) is None:
                return

            value.append(hex(temp))

        self.set_state(definition["key"], value)

    def try_parse_version(self, data, definition):
        code = get_code(definition, "read")
        f = "{:1x}" if "hex" in definition else "{:1d}"
        delimiter_digit, delimiter_register = (d, "-") if (d := definition.get("delimiter", '.')) is not None and isinstance(d, str) else (d.get("digit", "."), d.get("register", "-"))
        value = ""

        registers_count = len(definition["registers"])

        for r in definition["registers"]:
            if (temp := get_addr_value(data, code, r)) is None:
                return

            value += f.format(temp >> 12) + delimiter_digit + f.format(temp >> 8 & 0x0F) + delimiter_digit + f.format(temp >> 4 & 0x0F) + delimiter_digit + f.format(temp & 0x0F)

            if registers_count > 1:
                value += delimiter_register

        if value.endswith(delimiter_register):
            value = value[:-1]

        if (remove := definition.get("remove")) is not None:
            value = value.replace(remove, "")

        self.set_state(definition["key"], value.upper())

    def try_parse_datetime(self, data, definition):
        code = get_code(definition, "read")
        value = ""

        registers_count = len(definition["registers"])

        for i, r in enumerate(definition["registers"]):
            if (temp := get_addr_value(data, code, r)) is None:
                return

            if registers_count == 3:
                if i == 0:
                    value += str(temp >> 8) + "/" + str(temp & 0xFF) + "/"
                elif i == 1:
                    value += str(temp >> 8) + " " + str(temp & 0xFF) + ":"
                elif i == 2:
                    value += str(temp >> 8) + ":" + str(temp & 0xFF)
                else:
                    value += str(temp >> 8) + str(temp & 0xFF)
            elif registers_count == 6:
                if i == 0 or i == 1:
                    value += str(temp) + "/"
                elif i == 2:
                    value += str(temp) + " "
                elif i == 3 or i == 4:
                    value += str(temp) + ":"
                else:
                    value += str(temp)

        if value.endswith(":"):
            value = value[:-1]

        try:
            if not "platform" in definition:
                value = datetime.strptime(value, DATETIME_FORMAT)
            self.set_state(definition["key"], value)
        except Exception as e:
            _LOGGER.debug(f"ParameterParser.try_parse_datetime: data: {data}, definition: {definition} [{strepr(e)}]")

    def try_parse_time(self, data, definition):
        code = get_code(definition, "read")
        f, d = ("{:02d}", get_or_def(definition, "dec", 100)) if not "hex" in definition else ("{:02x}", get_or_def(definition, "hex", 0x100))
        offset = definition.get("offset")
        value = ""

        registers_count = len(definition["registers"])

        for i, r in enumerate(definition["registers"]):
            if (temp := get_addr_value(data, code, r)) is None:
                return

            if registers_count == 1:
                high, low = div_mod(temp, d)
                value = str(f.format(int(high))) + ":" + str(f.format(int(low)))
            else:
                if temp >= d:
                    f = "{:02d}"
                    if offset:
                        temp -= offset
                    high, low = div_mod(temp, d)
                    temp = f"{high}{low}"
                value += str(f.format(int(temp)))
                if i == 0 or (i == 1 and registers_count > 2):
                    value += ":"

        self.set_state(definition["key"], value)

    def try_parse_raw(self, data, definition):
        code = get_code(definition, "read")
        value = []

        for r in definition["registers"]:
            if (temp := get_addr_value(data, code, r)) is None:
                return

            value.append(temp)

        self.set_state(definition["key"], value)
