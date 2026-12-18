import assert from 'node:assert/strict';
import {test} from 'node:test';
import {extractErrorDetail} from './error-detail.ts';

test('extractErrorDetail formats FastAPI 422 validation error arrays into plain text', () => {
  const detail = [
    {
      type: 'value_error',
      loc: ['body', 'phone'],
      msg: 'Value error, 手机号只能包含数字、空格、括号、加号和横线',
      input: '备注测试',
      ctx: {error: {}},
    },
  ];
  assert.equal(extractErrorDetail(detail), '手机号只能包含数字、空格、括号、加号和横线');
});

test('extractErrorDetail joins multiple validation errors and strips Value error prefixes', () => {
  const detail = [
    {msg: 'Value error, 第一条错误'},
    {msg: 'String should have at most 32 characters'},
  ];
  assert.equal(extractErrorDetail(detail), '第一条错误；String should have at most 32 characters');
});

test('extractErrorDetail handles strings, objects, and empty values safely', () => {
  assert.equal(extractErrorDetail('普通错误'), '普通错误');
  assert.equal(extractErrorDetail({msg: 'Value error, 单条对象'}), '单条对象');
  assert.equal(extractErrorDetail({unknown: 123}), '');
  assert.equal(extractErrorDetail(null), '');
  assert.equal(extractErrorDetail(undefined), '');
});
