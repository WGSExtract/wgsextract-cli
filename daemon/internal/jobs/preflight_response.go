package jobs

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
)

type responseField struct{ definition, field string }

func responseObject(raw json.RawMessage) (map[string]json.RawMessage, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	if fields == nil {
		return nil, errors.New("expected an object")
	}
	return fields, nil
}

// decodeResponseFields decodes a closed response object. The generated struct tags
// carry the schema's properties and requiredness: a field without omitempty is
// required, and other fields are refused.
func decodeResponseFields(fields map[string]json.RawMessage, target reflect.Value) error {
	typ := target.Type()
	known := 0
	for i := range typ.NumField() {
		name, options, _ := strings.Cut(typ.Field(i).Tag.Get("json"), ",")
		raw, ok := fields[name]
		if !ok {
			if options == "omitempty" {
				continue
			}
			return fmt.Errorf("%s missing %s", typ.Name(), name)
		}
		known++
		field := target.Field(i)
		// In these models required pointers are nullable. Optional pointers
		// distinguish absence from an explicit zero, not from null.
		if options == "" && field.Kind() == reflect.Pointer && string(raw) == "null" {
			continue
		}
		if err := decodeResponseValue(raw, field); err != nil {
			return fmt.Errorf("%s.%s: %w", typ.Name(), name, err)
		}
		key := responseField{typ.Name(), name}
		field = reflect.Indirect(field)
		if allowed, ok := scanEnums[key]; ok && !slices.Contains(allowed, field.String()) {
			return fmt.Errorf("%s.%s: unknown value %q", typ.Name(), name, field.String())
		}
		if minimum, ok := scanMinimums[key]; ok && field.Float() < minimum {
			return fmt.Errorf("%s.%s: below %v", typ.Name(), name, minimum)
		}
	}
	if known != len(fields) {
		return fmt.Errorf("%s has unknown fields", typ.Name())
	}
	return validatePreflightFields(target.Addr().Interface())
}

func decodeResponseValue(raw json.RawMessage, target reflect.Value) error {
	switch target.Kind() {
	case reflect.Pointer:
		target.Set(reflect.New(target.Type().Elem()))
		return decodeResponseValue(raw, target.Elem())
	case reflect.Struct:
		if disk, ok := target.Addr().Interface().(*DiskEstimate); ok {
			parsed, err := parseDiskEstimateResponse(raw)
			if err != nil {
				return err
			}
			*disk = *parsed
			return nil
		}
		fields, err := responseObject(raw)
		if err != nil {
			return err
		}
		return decodeResponseFields(fields, target)
	case reflect.Slice:
		var items []json.RawMessage
		if err := json.Unmarshal(raw, &items); err != nil {
			return err
		}
		if items == nil {
			return errors.New("expected an array")
		}
		target.Set(reflect.MakeSlice(target.Type(), len(items), len(items)))
		for i, item := range items {
			if err := decodeResponseValue(item, target.Index(i)); err != nil {
				return fmt.Errorf("item %d: %w", i, err)
			}
		}
		return nil
	case reflect.Float64:
		// Every number in these definitions is an integer kept as float64.
		number, ok := diskEstimateInteger(raw)
		if !ok {
			return errors.New("expected an integer")
		}
		target.SetFloat(number)
		return nil
	default:
		if string(raw) == "null" {
			return errors.New("unexpected null")
		}
		return json.Unmarshal(raw, target.Addr().Interface())
	}
}
