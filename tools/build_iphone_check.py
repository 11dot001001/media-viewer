"""Encode the Find Photos predicate in Cherri's unsigned shortcut for iOS import.

Compile the shortcut with Cherri 2.4 and --skip-sign, then pass the unsigned
file and an XML output path to this script. Use --read-only for the favorites
export or diagnostics. Sign the resulting XML separately.
"""

import argparse
import plistlib
from pathlib import Path


def filter_predicate(property_name, operator, values):
    return {
        'Value': {
            'WFActionParameterFilterPrefix': 1,
            'WFContentPredicateBoundedDate': False,
            'WFActionParameterFilterTemplates': [{
                'Operator': operator,
                'Property': property_name,
                'Removable': True,
                'Values': values,
            }],
        },
        'WFSerializationType': 'WFContentPredicateTableTemplate',
    }


def encode_photo_predicate(workflow):
    for step in workflow['WFWorkflowActions']:
        action = step['WFWorkflowActionIdentifier']
        params = step.get('WFWorkflowActionParameters', {})
        if action == 'is.workflow.actions.adjustdate' and 'MediaViewerSeconds' in params:
            seconds = params.pop('MediaViewerSeconds')['Value']
            origin = params.pop('MediaViewerDateOrigin')['Value']
            params['WFDate'] = {'Value': {'string': '\ufffc', 'attachmentsByRange': {'{0, 1}': origin}},
                                'WFSerializationType': 'WFTextTokenString'}
            params['WFAdjustOperation'] = 'Add'
            # Shortcuts stores the bare variable reference in both duration fields.
            params['WFDuration'] = {'Value': {'Magnitude': seconds, 'Unit': 'sec'},
                                    'WFSerializationType': 'WFQuantityFieldValue'}
            params['WFAdjustOffsetPicker'] = {
                'Value': {'Operation': 'Add', 'Unit': 'Second', 'Value': seconds},
                'WFSerializationType': 'WFTimeOffsetValue',
            }
        if action != 'is.workflow.actions.filter.photos':
            continue
        if 'MediaViewerStart' in params:
            start = params.pop('MediaViewerStart')
            end = params.pop('MediaViewerEnd')
            if any(bound.get('WFSerializationType') != 'WFTextTokenAttachment' for bound in (start, end)):
                raise ValueError('Expected two date variables from Cherri')
            predicate = filter_predicate('Date Taken', 1003, {'Date': start, 'AnotherDate': end})
            if 'MediaViewerVideoMode' in params:
                video = {'Value': 'Video', 'WFSerializationType': 'WFStringSubstitutableState'}
                mode = {'only': 4, 'exclude': 5}[params.pop('MediaViewerVideoMode')]
                media = filter_predicate('Media Type', mode, {'Unit': 4, 'Enumeration': video})
                predicate['Value']['WFActionParameterFilterTemplates'].extend(media['Value']['WFActionParameterFilterTemplates'])
            params['WFContentItemFilter'] = predicate
        elif 'MediaViewerFavorites' in params:
            params.pop('MediaViewerFavorites')
            predicate = filter_predicate('Is Favorite', 4, {'Bool': True, 'Unit': 4})
            video = {'Value': 'Video', 'WFSerializationType': 'WFStringSubstitutableState'}
            exclusion = filter_predicate('Media Type', 5, {'Unit': 4, 'Enumeration': video})
            predicate['Value']['WFActionParameterFilterTemplates'].extend(exclusion['Value']['WFActionParameterFilterTemplates'])
            params['WFContentItemFilter'] = predicate
            params['WFContentItemLimitEnabled'] = False
        elif 'MediaViewerVideoMode' in params:
            mode = params.pop('MediaViewerVideoMode')
            operator = {'only': 4, 'exclude': 5}[mode]
            enumeration = {'Value': 'Video', 'WFSerializationType': 'WFStringSubstitutableState'}
            params['WFContentItemFilter'] = filter_predicate('Media Type', operator, {'Unit': 4, 'Enumeration': enumeration})
        else:
            search = params['WFContentItemFilter']
            if search.get('WFSerializationType') != 'WFTextTokenString':
                raise ValueError('Expected the search text token from Cherri')
            params['WFContentItemFilter'] = filter_predicate('Name', 99, {'String': search, 'Unit': 4})
            params['WFContentItemLimitEnabled'] = True
            params['WFContentItemLimitNumber'] = 41


def validate_control_flow(workflow):
    stack = []
    groups = set()
    for step in workflow['WFWorkflowActions']:
        params = step.get('WFWorkflowActionParameters', {})
        group = params.get('GroupingIdentifier')
        if group is None:
            continue
        mode = params.get('WFControlFlowMode')
        if mode == 0:
            if group in groups:
                raise ValueError(f'Workflow uses a control group more than once: {group}')
            groups.add(group)
            stack.append(group)
        elif not stack or stack[-1] != group or mode not in (1, 2):
            raise ValueError(f'Workflow has an unmatched control action: {group}')
        elif mode == 2:
            stack.pop()
    if stack:
        raise ValueError(f'Workflow has an unclosed control group: {stack[-1]}')


def validate_photo_list(workflow, *, basket=False):
    actions = [(step['WFWorkflowActionIdentifier'], step.get('WFWorkflowActionParameters', {}))
               for step in workflow['WFWorkflowActions']]
    by_id = {params['UUID']: (name, params) for name, params in actions if 'UUID' in params}
    writes = [(name, params) for name, params in actions if params.get('WFVariableName') == 'verifiedPhotos']
    write_names = [name for name, _ in writes]
    if len(writes) < 2 or write_names[0] != 'is.workflow.actions.setvariable' or any(
        name != 'is.workflow.actions.appendvariable' for name in write_names[1:]
    ):
        raise ValueError('The verified photo list must have one initializer followed only by appends')
    init, *appends = (by_id[params['WFInput']['Value']['OutputUUID']] for _, params in writes)
    if init[0] != 'is.workflow.actions.list' or init[1].get('WFItems') != []:
        raise ValueError('The verified photo list must start empty')
    if any(name != 'is.workflow.actions.getitemfromlist' or params.get('WFItemSpecifier') != 'Item At Index'
           for name, params in appends):
        raise ValueError('The verified photo list must receive one explicitly indexed item')

    deletions = [i for i, (name, _) in enumerate(actions) if name == 'is.workflow.actions.deletephotos']
    posts = [i for i, (_, params) in enumerate(actions) if params.get('WFHTTPMethod') == 'POST']
    if deletions:
        if len(deletions) != 1 or deletions[0] == 0:
            raise ValueError('Delete Photos must follow an explicit cancellable confirmation')
        deletion = deletions[0]
        before, confirmation = actions[deletion - 1]
        if before != 'is.workflow.actions.alert' or confirmation.get('WFAlertActionCancelButtonShown') is not True:
            raise ValueError('Delete Photos must follow an explicit cancellable confirmation')
        target = actions[deletion][1]['photos']['Value']
        if target != {'Type': 'Variable', 'VariableName': 'verifiedPhotos'}:
            raise ValueError('Delete Photos can only receive the verified photo list')
    if posts:
        if not deletions or posts[-1] <= deletions[0] or (len(posts) != 1 and not basket):
            raise ValueError('A receipt can only be sent after Delete Photos')
        for post in posts[:-1]:
            fields = actions[post][1]['WFJSONValues']['Value']['WFDictionaryFieldValueItems']
            if post >= deletions[0] or {field['WFKey']['Value']['string'] for field in fields} != {
                'group', 'stage', 'photos', 'sha1',
            }:
                raise ValueError('Basket search can only send counters and SHA-1 before deletion')
        receipt_body = actions[posts[-1]][1]['WFJSONValues']['Value']['WFDictionaryFieldValueItems']
        if len(receipt_body) != 1:
            raise ValueError('A receipt can only contain the verified hashes')
        field, = receipt_body
        key = field['WFKey']['Value']['string']
        value = field['WFValue']['Value']
        if key != 'sha1' or value != {'string': '\ufffc', 'attachmentsByRange': {
            '{0, 1}': {'Type': 'Variable', 'VariableName': 'seenHashes'},
        }}:
            raise ValueError('A receipt can only contain the verified hashes')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('compiled', type=Path)
    parser.add_argument('unsigned_xml', type=Path)
    parser.add_argument('--read-only', '--favorites', dest='read_only', action='store_true')
    parser.add_argument('--basket', action='store_true')
    args = parser.parse_args()
    workflow = plistlib.loads(args.compiled.read_bytes())
    validate_control_flow(workflow)
    if not args.read_only:
        validate_photo_list(workflow, basket=args.basket)
    elif any('delete' in step['WFWorkflowActionIdentifier'] for step in workflow['WFWorkflowActions']):
        raise ValueError('Delete actions are forbidden in read-only workflows')
    encode_photo_predicate(workflow)
    args.unsigned_xml.write_bytes(plistlib.dumps(workflow))
