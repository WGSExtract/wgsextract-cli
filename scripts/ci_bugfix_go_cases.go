//go:build ignore

// Lists the Go tests a bug fix added or changed, for the bugfix red-green check.
//
// Reads a JSON array of {file, before, after} from stdin ("after" is null for a
// deleted file) and writes {file: {"tests": [...], "excluded": bool}}. Sources
// are compared as tokens, so comments and formatting don't count as a change,
// and neither does renaming or moving a test within the changed files.
package main

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/build"
	"go/parser"
	"go/scanner"
	"go/token"
	"io"
	"os"
	"path"
	"strings"
	"unicode"
	"unicode/utf8"
)

type change struct {
	File   string  `json:"file"`
	Before string  `json:"before"`
	After  *string `json:"after"`
}

type selection struct {
	Tests    []string `json:"tests"`
	Excluded bool     `json:"excluded"`
}

type declarations struct {
	tests  []string
	source map[string]string // test name -> tokens after the name
	shared map[string]string // helpers, types, variables and constants
}

func isTest(fn *ast.FuncDecl) bool {
	rest, ok := strings.CutPrefix(fn.Name.Name, "Test")
	if !ok || fn.Recv != nil {
		return false
	}
	if first, _ := utf8.DecodeRuneInString(rest); rest != "" && unicode.IsLower(first) {
		return false
	}
	params := fn.Type.Params.List
	if len(params) != 1 || len(params[0].Names) > 1 {
		return false
	}
	if fn.Name.Name == "TestMain" {
		pointer, ok := params[0].Type.(*ast.StarExpr)
		if !ok {
			return false
		}
		switch typ := pointer.X.(type) {
		case *ast.SelectorExpr:
			return typ.Sel.Name == "T"
		case *ast.Ident:
			return typ.Name == "T"
		}
		return false
	}
	return true
}

// tokens drops comments, plus the trailing commas and semicolons that depend
// only on line breaks.
func tokens(source string) string {
	files := token.NewFileSet()
	var scan scanner.Scanner
	scan.Init(files.AddFile("", -1, len(source)), []byte(source), nil, 0)
	var out []string
	for {
		_, kind, literal := scan.Scan()
		if kind == token.EOF {
			return strings.TrimSuffix(strings.Join(out, "\x00"), "\x00;")
		}
		if kind == token.RPAREN || kind == token.RBRACE || kind == token.RBRACK {
			for len(out) > 0 && (out[len(out)-1] == "," || out[len(out)-1] == ";") {
				out = out[:len(out)-1]
			}
		}
		if kind.IsLiteral() {
			out = append(out, literal)
		} else {
			out = append(out, kind.String())
		}
	}
}

func parse(name, source string) (declarations, error) {
	found := declarations{source: map[string]string{}, shared: map[string]string{}}
	if source == "" {
		return found, nil
	}
	files := token.NewFileSet()
	tree, err := parser.ParseFile(files, name, source, parser.SkipObjectResolution)
	if err != nil {
		return found, err
	}
	text := func(start, end token.Pos) string {
		return tokens(source[files.PositionFor(start, false).Offset:files.PositionFor(end, false).Offset])
	}
	for _, decl := range tree.Decls {
		switch node := decl.(type) {
		case *ast.FuncDecl:
			if isTest(node) {
				found.tests = append(found.tests, node.Name.Name)
				found.source[node.Name.Name] = text(node.Name.End(), node.End())
				continue
			}
			receiver := ""
			if node.Recv != nil {
				receiver = text(node.Recv.Pos(), node.Recv.End())
			}
			// A file can declare several init functions.
			found.shared["func "+receiver+node.Name.Name] += text(node.Pos(), node.End())
		case *ast.GenDecl:
			if node.Tok == token.IMPORT {
				continue
			}
			for index, spec := range node.Specs {
				body := node.Tok.String() + " " + text(spec.Pos(), spec.End())
				if node.Tok == token.CONST {
					// iota makes a constant depend on its position in the group.
					body += fmt.Sprint(" ", index)
				}
				key := body
				switch named := spec.(type) {
				case *ast.TypeSpec:
					key = named.Name.Name
				case *ast.ValueSpec:
					if first := named.Names[0].Name; first != "_" {
						key = first
					}
				}
				found.shared[key] = body
			}
		}
	}
	return found, nil
}

// sharedChanged reports whether a declaration that existing tests can already
// use was edited or removed. A new helper only matters to the tests that call
// it, except that init and TestMain run for every test.
func sharedChanged(before, after declarations) bool {
	for name, source := range before.shared {
		if after.shared[name] != source {
			return true
		}
	}
	for _, name := range []string{"func init", "func TestMain"} {
		if after.shared[name] != before.shared[name] {
			return true
		}
	}
	return false
}

// builds reports whether go test compiles the file on this platform.
func builds(file, source string) (bool, error) {
	context := build.Default
	context.OpenFile = func(string) (io.ReadCloser, error) {
		return io.NopCloser(strings.NewReader(source)), nil
	}
	return context.MatchFile(path.Dir(file), path.Base(file))
}

func run() error {
	var changes []change
	if err := json.NewDecoder(os.Stdin).Decode(&changes); err != nil {
		return err
	}
	id := func(file, test string) string { return path.Dir(file) + "\x00" + test }
	before := make([]declarations, len(changes))
	after := make([]declarations, len(changes))
	parentTests := map[string]string{}
	headTests := map[string]bool{}
	for index, item := range changes {
		var err error
		if before[index], err = parse(item.File, item.Before); err != nil {
			return err
		}
		for name, source := range before[index].source {
			parentTests[id(item.File, name)] = source
		}
		if item.After == nil {
			continue
		}
		if after[index], err = parse(item.File, *item.After); err != nil {
			return err
		}
		for name := range after[index].source {
			headTests[id(item.File, name)] = true
		}
	}
	// Each removed test accounts for one new test with the same source.
	renamed := map[string]int{}
	for key, source := range parentTests {
		if !headTests[key] {
			renamed[source]++
		}
	}
	selected := map[string]selection{}
	for index, item := range changes {
		if item.After == nil {
			continue
		}
		matches, err := builds(item.File, *item.After)
		if err != nil {
			return err
		}
		result := selection{Tests: []string{}, Excluded: !matches}
		all := sharedChanged(before[index], after[index])
		for _, name := range after[index].tests {
			source := after[index].source[name]
			old, existed := parentTests[id(item.File, name)]
			if !existed && renamed[source] > 0 {
				renamed[source]--
				old, existed = source, true
			}
			if all || !existed || old != source {
				result.Tests = append(result.Tests, name)
			}
		}
		selected[item.File] = result
	}
	return json.NewEncoder(os.Stdout).Encode(selected)
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
